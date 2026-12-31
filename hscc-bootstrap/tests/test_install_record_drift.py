"""Record-based drift law (BOOTSTRAP-DRIFT t_f1b0abf8).

The GAP-E-1 guard compared the deployed file with the INCOMING payload, so
every version bump screamed "OPERATOR DRIFT" for each shipped file in every
destination — measured on a real 2.25.1 -> 2.26.0 upgrade, five times each
for four files nobody had touched. A warning every upgrade is a warning
nobody reads on the day somebody really edited a file.

The law these tests pin:

* the installer records what it installed (plugins_dir-relative path ->
  sha256) per destination, at ``install_payload.INSTALL_RECORD_FILE``;
* drift = deployed file differs from THAT RECORD;
* record-equal but different from the new payload = a normal upgrade:
  overwrite silently, exit 0;
* a user-deleted file is not drift;
* no usable record (every install predating this check, or a broken file)
  is the FIRST upgrade: differing files are still preserved, but the pass
  prints one plain line naming the real folder and exits 0, not 3.

Temp folders only — the live ~/.hermes is never a target.
"""

import hashlib
import json
import os
import pathlib
import subprocess
import sys

import install_payload


def _repo_at(tmp_path, ver):
    """Payload shape mirroring the real one: one dir entry + one root FILE
    entry (the two faces of the measured bug — VERSION and CHANGELOG.md are
    exactly this root-file shape)."""
    repo = tmp_path / "repo"
    plug = repo / "hscc-cluster"
    plug.mkdir(parents=True, exist_ok=True)
    (plug / "__init__.py").write_text(f"x={ver}\n")
    (repo / "VERSION").write_text(f"{ver}.0\n")
    return repo, ["hscc-cluster", "VERSION"]


def _bump(repo):
    """git-pull stand-in: the same repo paths now ship new bytes (no edits)."""
    (repo / "hscc-cluster" / "__init__.py").write_text("x=99\n")
    (repo / "VERSION").write_text("99.0\n")


# ── the record exists: drift is measured against what was installed ─────────

def test_upgrade_with_no_user_edits_is_silent(tmp_path):
    """THE regression: version A installed, version B lands, nobody edited
    anything -> no drift, nothing preserved, exit-0 path. Red on main: both
    changed files are flagged against the incoming payload."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")

    _bump(repo)
    res = install_payload.install_payload(repo, plugins, payload, ts="B")

    assert res["drifted"] == []
    assert res["drift_detected"] is False
    assert res["first_run"] is False
    # the new bytes still land
    assert (plugins / "VERSION").read_text() == "99.0\n"
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=99\n"
    # ...and nothing was mistaken for operator work
    bak = tmp_path / "plugins-backups"
    assert not bak.exists() or not list(bak.glob("*.drifted.*"))


def test_edited_file_flagged_alone_and_preserved(tmp_path):
    """A genuine edit at v1, then an upgrade that also bumps other files:
    ONLY the edited file is drift, its copy is preserved verbatim, the
    payload wins the live path."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")

    (plugins / "hscc-cluster" / "__init__.py").write_text("OPERATOR PATCH\n")
    _bump(repo)
    res = install_payload.install_payload(repo, plugins, payload, ts="B")

    assert {d["path"] for d in res["drifted"]} == {"hscc-cluster/__init__.py"}
    assert res["drift_detected"] is True
    bak = (tmp_path / "plugins-backups" / "hscc-cluster.drifted.bak-B"
           / "__init__.py")
    assert bak.read_text() == "OPERATOR PATCH\n"
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=99\n"


def test_user_deleted_file_is_not_drift(tmp_path):
    """A file the user deleted is gone, not drifted: re-install it silently."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")

    (plugins / "hscc-cluster" / "__init__.py").unlink()
    res = install_payload.install_payload(repo, plugins, payload, ts="B")

    assert res["drifted"] == []
    assert res["drift_detected"] is False
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_second_upgrade_run_changes_nothing(tmp_path):
    """Re-running the SAME version converges: everything unchanged, zero
    backup churn (the t_76bb199c fixed point still holds with a record)."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")
    _bump(repo)
    install_payload.install_payload(repo, plugins, payload, ts="B")

    res = install_payload.install_payload(repo, plugins, payload, ts="C")
    assert res["installed"] == []
    assert set(res["unchanged"]) == {"hscc-cluster", "VERSION"}
    assert res["drifted"] == []
    assert res["backed_up"] == []


# ── no record yet: the first upgrade must not cry drift ─────────────────────

def _simulate_pre_record_deploy(repo, plugins, payload, ts):
    """Install, then remove the record — exactly a tree deployed by 2.26.0
    or older, where nothing recorded what the last install wrote."""
    install_payload.install_payload(repo, plugins, payload, ts=ts)
    (plugins / install_payload.INSTALL_RECORD_FILE).unlink()


def test_first_upgrade_without_record_preserves_without_drift(tmp_path):
    """No record: differing files are still preserved (nothing is lost), but
    the pass is NOT a drift — drift_detected False, exit-0 path, first_run
    True."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    _simulate_pre_record_deploy(repo, plugins, payload, "A")

    _bump(repo)
    res = install_payload.install_payload(repo, plugins, payload, ts="B")

    assert res["drift_detected"] is False
    assert res["drifted"] == []
    assert res["first_run"] is True
    assert {d["path"] for d in res["first_run_preserved"]} == {
        "hscc-cluster/__init__.py", "VERSION"}
    assert all(d["preserved"] for d in res["first_run_preserved"])
    # the operator-era files survive in the drifted collections, same as today
    bak = tmp_path / "plugins-backups"
    assert (bak / "hscc-cluster.drifted.bak-B" / "__init__.py").read_text() \
        == "x=1\n"
    assert (bak / "VERSION.drifted.bak-B" / "VERSION").read_text() == "1.0\n"
    # the pass is NOT flagged as drift but the record now exists -> the next
    # upgrade is a normal one
    assert (plugins / install_payload.INSTALL_RECORD_FILE).is_file()
    res2 = install_payload.install_payload(repo, plugins, payload, ts="C")
    assert res2["drifted"] == [] and res2["first_run"] is False


def test_broken_record_counts_as_no_record(tmp_path):
    """Garbage in the record file is indistinguishable from its absence:
    first-run behaviour, nothing lost, no drift."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")
    (plugins / install_payload.INSTALL_RECORD_FILE).write_text("{not json{{{\n")

    _bump(repo)
    res = install_payload.install_payload(repo, plugins, payload, ts="B")

    assert res["first_run"] is True
    assert res["drifted"] == []
    assert res["drift_detected"] is False
    assert len(res["first_run_preserved"]) == 2


def test_record_with_wrong_shapes_counts_as_no_record(tmp_path):
    """A JSON record whose values are not path->string maps is broken too —
    never treated as authoritative."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")
    (plugins / install_payload.INSTALL_RECORD_FILE).write_text(
        json.dumps({"VERSION": 12345}))

    _bump(repo)
    res = install_payload.install_payload(repo, plugins, payload, ts="B")
    assert res["first_run"] is True
    assert res["drifted"] == []


# ── the record itself ────────────────────────────────────────────────────────

def test_record_written_per_destination_and_matches_deployed_bytes(tmp_path):
    """Each destination (root + every profile copy) carries its own record;
    every value is the sha256 of the deployed byte at that relative path;
    the atomic write leaves no tmp litter."""
    repo, payload = _repo_at(tmp_path, 1)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    prof = root / "profiles" / "worker" / "plugins"
    prof.mkdir(parents=True)

    res = install_payload.install_payload_profiles(
        repo, plugins, payload, ts="A", target_profiles=["worker"],
        hscc_dir=tmp_path / "hscc-sealed")

    assert [p["profile"] for p in res["profiles"]] == ["worker"]
    for pdir in (plugins, prof):
        rec_path = pdir / install_payload.INSTALL_RECORD_FILE
        assert rec_path.is_file(), pdir
        rec = json.loads(rec_path.read_text())
        assert set(rec) == {"hscc-cluster/__init__.py", "VERSION"}
        for rel, want in rec.items():
            assert hashlib.sha256((pdir / rel).read_bytes()).hexdigest() == want
    assert not list(plugins.glob("*.tmp-*"))
    assert not list(prof.glob("*.tmp-*"))


def test_record_never_ships_as_payload_and_never_forces_recopy(tmp_path):
    """The record sits at the plugins root, OUTSIDE every payload entry: the
    copy, the fixed-point 'unchanged' check and the drift guard must all
    ignore it (a re-run is still a true no-op — no backup, no re-write)."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")

    def snapshot():
        return {p.relative_to(plugins): (p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(plugins.rglob("*")) if p.is_file()}

    before = snapshot()
    res = install_payload.install_payload(repo, plugins, payload, ts="B")
    assert res["installed"] == []
    assert res["drifted"] == []
    assert snapshot() == before


def test_skip_path_writes_no_record(tmp_path):
    """The in-place layout (repo == plugins) installs nothing, so it records
    nothing."""
    repo, payload = _repo_at(tmp_path, 1)
    res = install_payload.install_payload(repo, repo, payload, ts="A")
    assert res["skipped"] is True
    assert not (repo / install_payload.INSTALL_RECORD_FILE).exists()


def test_no_backup_pass_still_writes_the_record(tmp_path):
    """--no-backup changes what is preserved, not what is true: the record
    tracks what was installed either way."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A",
                                    backup=False)
    assert (plugins / install_payload.INSTALL_RECORD_FILE).is_file()


# ── profile copies ───────────────────────────────────────────────────────────

def test_profile_copy_drifts_only_from_its_own_record(tmp_path):
    """A fan-out upgrade with a patch in ONE profile: the clean destinations
    stay silent; only the patched file in the patched home is drift."""
    repo, payload = _repo_at(tmp_path, 1)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    prof = root / "profiles" / "worker" / "plugins"
    prof.mkdir(parents=True)
    install_payload.install_payload_profiles(
        repo, plugins, payload, ts="A", target_profiles=["worker"],
        hscc_dir=tmp_path / "hscc-sealed")

    _bump(repo)
    (prof / "hscc-cluster" / "__init__.py").write_text("profile-local patch\n")
    res = install_payload.install_payload_profiles(
        repo, plugins, payload, ts="B", target_profiles=["worker"],
        hscc_dir=tmp_path / "hscc-sealed")

    assert res["drifted"] == []          # root bumped but NOT drifted
    prof_res = [p for p in res["profiles"] if p.get("drifted")]
    assert len(prof_res) == 1
    assert [d["path"] for d in prof_res[0]["drifted"]] == [
        "hscc-cluster/__init__.py"]
    assert res["drift_detected"] is True


# ── the CLI contract bootstrap.sh consumes ───────────────────────────────────

def _cli_env(tmp_path, repo, plugins):
    env = {**os.environ, "REPO_ROOT": str(repo), "PLUGINS": str(plugins),
           "HSCC_DIR": str(tmp_path / "hscc-sealed")}
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)
    return env


def _run_cli(tmp_path, repo, plugins, *flags, stdin=None):
    return subprocess.run(
        [sys.executable, str(pathlib.Path(install_payload.__file__)), *flags],
        capture_output=True, text=True,
        env=_cli_env(tmp_path, repo, plugins), input=stdin, timeout=120)


def test_cli_normal_upgrade_exits_zero_and_edit_exits_three(tmp_path):
    """Full CLI law: v1 install (rc 0) -> version bump only: rc 0, silent.
    Then a real edit + bump: rc 3, flagged for the edited file only."""
    repo, _ = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"

    r1 = _run_cli(tmp_path, repo, plugins)
    assert r1.returncode == 0, r1.stderr[-800:]

    _bump(repo)
    r2 = _run_cli(tmp_path, repo, plugins)
    assert r2.returncode == 0, f"normal upgrade cried rc={r2.returncode}"

    (plugins / "VERSION").write_text("MY OWN VERSION\n")
    (repo / "VERSION").write_text("100.0\n")
    r3 = _run_cli(tmp_path, repo, plugins)
    assert r3.returncode == 3, f"real edit must still exit 3: {r3.stdout[:400]}"
    res = json.loads(r3.stdout)
    assert {d["path"] for d in res["drifted"]} == {"VERSION"}


def test_cli_first_upgrade_without_record_exits_zero(tmp_path):
    """The 2.26.0-older upgrade path through the real CLI: rc 0, files kept,
    one plain first-run line is available to bootstrap.sh."""
    repo, _ = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    r1 = _run_cli(tmp_path, repo, plugins)
    assert r1.returncode == 0, r1.stderr[-800:]
    (plugins / install_payload.INSTALL_RECORD_FILE).unlink()

    _bump(repo)
    r2 = _run_cli(tmp_path, repo, plugins)
    assert r2.returncode == 0, f"first-run upgrade must exit 0: {r2.stdout[:400]}"
    res = json.loads(r2.stdout)
    assert res["first_run"] is True
    assert res["drift_detected"] is False

    rep = _run_cli(tmp_path, repo, plugins, "--report-drift", stdin=r2.stdout)
    assert rep.returncode == 0, rep.stderr[-400:]
    assert "First upgrade with the drift check" in rep.stdout


def test_cli_report_drift_names_folders_that_exist_on_disk(tmp_path):
    """The bash-side law: bootstrap.sh renders its warning ONLY from
    ``--report-drift`` output, and every folder it names must exist — the
    old text said ``*.bak-*-drifted/``, a shape that never existed."""
    repo, _ = _repo_at(tmp_path, 1)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    prof = root / "profiles" / "worker" / "plugins"
    prof.mkdir(parents=True)
    env = _cli_env(tmp_path, repo, plugins)
    run = subprocess.run(
        [sys.executable, str(pathlib.Path(install_payload.__file__))],
        capture_output=True, text=True, env=env, timeout=120)
    assert run.returncode == 0, run.stderr[-800:]

    (repo / "VERSION").write_text("2.0\n")
    (plugins / "hscc-cluster" / "__main.py").write_text("mine\n")
    (prof / "hscc-cluster" / "__main.py").write_text("mine too\n")

    # install_payload_profiles is not a CLI verb; drive the function for the
    # two-destination case, then hand the SAME summary to the report CLI.
    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster", "VERSION"], ts="R",
        target_profiles=["worker"],
        hscc_dir=tmp_path / "hscc-sealed")
    assert res["drift_detected"] is True

    rep = subprocess.run(
        [sys.executable, str(pathlib.Path(install_payload.__file__)),
         "--report-drift"],
        capture_output=True, text=True, env=env, input=json.dumps(res),
        timeout=60)
    assert rep.returncode == 0, rep.stderr[-400:]
    out = rep.stdout
    assert "OPERATOR DRIFT" in out
    # each drifted path appears ONCE with a places count (spec 5)
    assert "hscc-cluster/__main.py (2 places)" in out

    named = [tok for line in out.splitlines()
             for tok in line.split() if tok.startswith(str(root))]
    assert named, "report named no folder at all:\n" + out
    for tok in named:
        assert pathlib.Path(tok.rstrip("/")).is_dir(), f"report names a folder that is not on disk: {tok}"


def test_bootstrap_sh_routes_through_the_report_and_drops_the_phantom_path():
    """bootstrap.sh wiring: the warning text is generated (no hand-written
    glob for the backup folder), the report flag is actually invoked, and the
    never-existing ``*.bak-*-drifted/`` shape is gone from the script."""
    boot = (pathlib.Path(install_payload.__file__).parent / "bootstrap.sh")
    text = boot.read_text()
    assert "--report-drift" in text
    assert "bak-*-drifted" not in text


def test_failed_record_write_never_blames_the_user_next_time(
        tmp_path, monkeypatch):
    """The record cannot be written on upgrade B: the record of A must not
    survive, or upgrade C reports every file B wrote as a user edit."""
    repo, payload = _repo_at(tmp_path, 1)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, payload, ts="A")

    _bump(repo)
    real_replace = os.replace

    def refuse(src, dst, **kw):
        if str(dst).endswith(install_payload.INSTALL_RECORD_FILE):
            raise OSError("disk full")
        return real_replace(src, dst, **kw)

    monkeypatch.setattr(install_payload.os, "replace", refuse)
    res = install_payload.install_payload(repo, plugins, payload, ts="B")
    assert "disk full" in res["install_record_error"]
    monkeypatch.undo()

    (repo / "VERSION").write_text("100.0\n")
    res = install_payload.install_payload(repo, plugins, payload, ts="C")
    assert res["drifted"] == []
    assert res["first_run"] is True


def _bootstrap_report_block():
    """The exact lines bootstrap.sh runs after the copy, cut from the file."""
    text = (pathlib.Path(install_payload.__file__).parent
            / "bootstrap.sh").read_text()
    start = text.index('    REPORT=""\n')
    end = text.index("  else\n", start)
    return text[start:end]


def _render(summary, rc):
    boot = pathlib.Path(install_payload.__file__).parent
    script = ('ok() { echo "OK $1"; }\nwarn() { echo "WARN $1"; }\n'
              + _bootstrap_report_block())
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=60,
        env={**os.environ, "COPY": json.dumps(summary), "COPY_RC": str(rc),
             "PYBIN": sys.executable, "BOOT_DIR": str(boot)}).stdout


def test_bootstrap_first_upgrade_note_is_not_a_warning(tmp_path):
    """"Nothing to do" with a warning sign in front is the noise this law
    removes; a real edit still warns."""
    rec = {"path": "VERSION", "backup": "b", "dir": str(tmp_path),
           "preserved": True}
    note = _render({"first_run_preserved": [rec]}, 0)
    assert note.startswith("OK First upgrade") and "WARN" not in note
    edit = _render({"drifted": [rec]}, 3)
    assert edit.startswith("WARN OPERATOR DRIFT") and "OK " not in edit

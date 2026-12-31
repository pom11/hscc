import os
import pathlib
import re

import install_payload

# ── repo-root test-dir census (shared by the two DIRS drift guards) ──────────
# Both guards below compare the tree's test dirs against the DIRS array in
# scripts/run_tests.sh, and both must use the runner's own definition of what is
# collectable or they disagree with it in both directions (false pass on an
# unregistered dir, false failure on one the runner can never run).
# Anchored on __file__, never the cwd: under run_tests.sh pytest runs with the
# repo root as cwd but the plugin dir on sys.path, and pytest's rootdir can move
# to the plugin when a plugin dir carries its own ini (t_95d864fc recorded the
# same anchoring requirement for hscc-project tests).
_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Mirrors pytest.ini `norecursedirs` (read back by _norecurse_names so the two
# cannot drift silently): a dir the runner does not even descend into cannot be
# collected by it, so requiring it in DIRS would be a false failure.
_NORECURSE_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
_NORECURSE_SKIP_SUFFIXES = (".egg-info",)


def _norecurse_names():
    """The `norecursedirs` patterns from pytest.ini at the repo root.

    Returns (exact_names, suffixes). A missing/blank pytest.ini fails closed to
    the hardcoded defaults instead of silently widening the census.
    """
    exact, suffixes = set(), []
    ini = _REPO_ROOT / "pytest.ini"
    if ini.is_file():
        for line in ini.read_text().splitlines():
            if not line.strip().startswith("norecursedirs"):
                continue
            rhs = line.split("=", 1)[1] if "=" in line else ""
            for pat in rhs.split():
                pat = pat.strip()
                if not pat:
                    continue
                if pat.startswith("*"):
                    suffixes.append(pat[1:])
                elif "*" not in pat and "?" not in pat:
                    exact.add(pat)
    return (exact or {".worktrees", "_archive", ".venv"}), tuple(suffixes) or (".egg-info",)


def _test_dirs_on_tree():
    """Every dir in the tree that holds `test_*.py` directly, as repo-relative
    posix paths — the census run_tests.sh would collect if it were pointed at the
    whole repo.

    Scoped to `git ls-files`: an untracked dir is not the repo's promise to test
    anything, and a scratch or generated dir must not turn the guard red.
    """
    import subprocess

    exact, suffixes = _norecurse_names()
    skip_dirs = _NORECURSE_SKIP_DIRS | exact

    out = subprocess.run(
        ["git", "ls-files", "*test_*.py"],
        cwd=_REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout
    dirs = set()
    for rel in out.splitlines():
        parts = rel.split("/")
        if any(p in skip_dirs or p.endswith(suffixes) for p in parts[:-1]):
            continue
        if parts[-1].startswith("test_") and len(parts) > 1:
            dirs.add("/".join(parts[:-1]))
    return dirs


def _dirs_listed_in_runner():
    """The DIRS=() array parsed out of the actual scripts/run_tests.sh."""
    script = (_REPO_ROOT / "scripts" / "run_tests.sh").read_text()
    m = re.search(r"DIRS=\(([^)]*)\)", script)
    assert m, "could not find DIRS=(...) in scripts/run_tests.sh"
    return set(m.group(1).split())


def _make_repo(tmp_path):
    """A fake repo with a plugin dir (incl. caches/tests) and a root file."""
    repo = tmp_path / "repo"
    plug = repo / "hscc-cluster"
    (plug / "__pycache__").mkdir(parents=True)
    (plug / "tests").mkdir()
    (plug / "__init__.py").write_text("x=1\n")
    (plug / "__pycache__" / "junk.pyc").write_text("bytecode")
    (plug / "tests" / "test_x.py").write_text("def test(): pass\n")
    (repo / "README.md").write_text("# hscc\n")
    return repo


def test_fresh_install_copies_and_excludes(tmp_path):
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster", "README.md"])

    assert res["skipped"] is False
    assert set(res["installed"]) == {"hscc-cluster", "README.md"}
    assert (plugins / "hscc-cluster" / "__init__.py").is_file()
    assert (plugins / "README.md").is_file()
    # caches/tests/pyc must NOT ship to runtime
    assert not (plugins / "hscc-cluster" / "__pycache__").exists()
    assert not (plugins / "hscc-cluster" / "tests").exists()


def test_reinstall_backs_up_then_overwrites(tmp_path):
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    # mutate runtime copy, then reinstall — old version should be backed up
    (plugins / "hscc-cluster" / "__init__.py").write_text("STALE\n")
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")

    backups = tmp_path / "plugins-backups"
    assert "hscc-cluster.bak-B" in res["backed_up"]
    assert (backups / "hscc-cluster.bak-B" / "__init__.py").read_text() == "STALE\n"
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"
    # No .bak-* entries remain inside plugins_dir
    assert not list(plugins.glob("hscc-cluster.bak-*"))


def test_no_backup_overwrites_in_place(tmp_path):
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    (plugins / "hscc-cluster" / "__init__.py").write_text("STALE\n")
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster"], backup=False, ts="B")

    assert res["backed_up"] == []
    assert not list(plugins.glob("hscc-cluster.bak-*"))  # nothing kept
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_self_install_guard_skips(tmp_path):
    repo = _make_repo(tmp_path)
    # repo IS the plugins dir → nothing to copy
    res = install_payload.install_payload(repo, repo, ["hscc-cluster"])
    assert res["skipped"] is True
    assert "in-place" in res["reason"]


def test_missing_payload_reported_not_fatal(tmp_path):
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster", "does-not-exist"])
    assert res["missing"] == ["does-not-exist"]
    assert "hscc-cluster" in res["installed"]


def test_idempotent_second_run_is_a_true_no_op(tmp_path):
    """t_76bb199c: the FIXED POINT. A re-run over an identical tree reports
    every entry unchanged and touches NOTHING — no backup dir is created, no
    byte and no mtime changes. (The inverted expectation — re-back-up on
    every pass — is exactly the ~13k-files/pass churn W1 measured across the
    per-profile fan-out, the reason bootstrap re-runs never converged.)"""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(
        repo, plugins, ["hscc-cluster", "README.md"], ts="1")

    def snapshot():
        return {p.relative_to(plugins): (p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(plugins.rglob("*")) if p.is_file()}

    before = snapshot()
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster", "README.md"], ts="2")

    assert res["installed"] == []
    assert set(res["unchanged"]) == {"hscc-cluster", "README.md"}
    assert res["backed_up"] == []
    assert res["drifted"] == []
    assert not (tmp_path / "plugins-backups").exists()
    assert snapshot() == before                       # zero byte / mtime churn
    assert not (plugins / "hscc-cluster" / "hscc-cluster").exists()
    assert not list(plugins.glob("*.bak-*"))


def test_deployed_pycache_never_forces_a_recopy(tmp_path):
    """Hermes byte-compiles the deployed tree after install. Those .pyc
    byproducts do not ship, so they must not count as a difference: an
    otherwise-identical pass with fresh __pycache__ still reaches the fixed
    point — and the .pyc files are left alone (a no-op does not clobber)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")

    pyc = plugins / "hscc-cluster" / "__pycache__" / "__init__.cpython-314.pyc"
    pyc.parent.mkdir()
    pyc.write_bytes(b"\xf2\x6e\r\n regenerated by hermes import")

    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")

    assert res["unchanged"] == ["hscc-cluster"]
    assert res["backed_up"] == []
    assert not (tmp_path / "plugins-backups").exists()
    assert pyc.read_bytes().endswith(b"import")       # untouched


def test_operator_extra_file_is_a_real_difference_not_a_skip(tmp_path):
    """Non-vacuity for the fixed point: a deployed file OUTSIDE the exclude
    rules that the payload lacks is a real difference — it must still take
    the backup path and be flagged as drift (never silently skipped past)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")

    (plugins / "hscc-cluster" / "operator-note.md").write_text("mine\n")
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")

    assert res["unchanged"] == []
    assert "hscc-cluster.bak-B" in res["backed_up"]
    assert [d["path"] for d in res["drifted"]] == ["hscc-cluster/operator-note.md"]


def test_force_still_skips_an_identical_tree(tmp_path):
    """force is 'overwrite DRIFTED files without ceremony', not 'rewrite
    identical files'. A fixed-point pass under force=True still destroys
    nothing: skipping writes strictly less than force-overwriting would."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")

    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster"], ts="B", force=True)

    assert res["unchanged"] == ["hscc-cluster"]
    assert res["backed_up"] == []
    assert not (tmp_path / "plugins-backups").exists()


def test_unreadable_file_fails_the_equality_closed(tmp_path, monkeypatch):
    """An entry we cannot hash cannot be CALLED identical — equality must
    fail closed so the backup path decides (mirrors _detect_entry_drift's
    fail-safe on unreadable files)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster", "README.md"], ts="A")
    monkeypatch.setattr(install_payload, "_sha_file", lambda _p: None)
    assert install_payload._deployed_matches_payload(
        repo / "hscc-cluster", plugins / "hscc-cluster") is False
    assert install_payload._deployed_matches_payload(
        repo / "README.md", plugins / "README.md") is False


def test_two_pass_fan_out_is_manifest_stable(tmp_path, monkeypatch):
    """t_76bb199c acceptance, at fan-out scale: two consecutive
    install_payload_profiles passes over a whole home (root plugins + the
    selected profile homes) leave the ENTIRE home tree — backups included —
    manifest-stable: 0 added, 0 removed, 0 changed. This is the card's
    full-tree md5-diff criterion pinned; the pre-fix tree grew ~13k files
    per re-run pass because every pass moved every deployed entry to a
    fresh timestamped plugins-backups dir."""
    import hashlib
    import os as _os
    from pathlib import Path

    monkeypatch.setenv("HSCC_DIR", str(tmp_path / "no-hscc-state"))
    repo = _make_repo(tmp_path)
    home = tmp_path / "home" / ".hermes"
    # 'general' = default main-orchestrator name (always selected);
    # 'worker' = a DEFAULT_TARGET_PROFILES seed member.
    for prof in ("general", "worker"):
        (home / "profiles" / prof / "plugins").mkdir(parents=True)
    payload = ["hscc-cluster", "README.md"]
    install_payload.install_payload_profiles(
        repo, home / "plugins", payload, ts="run1")

    def manifest():
        return {str((Path(dp) / fn).relative_to(home.parent.parent)):
                hashlib.sha256((Path(dp) / fn).read_bytes()).hexdigest()
                for dp, _dn, fns in _os.walk(home.parent.parent) for fn in fns}

    m1 = manifest()
    r2 = install_payload.install_payload_profiles(
        repo, home / "plugins", payload, ts="run2")
    m2 = manifest()

    assert set(m2) - set(m1) == set()      # nothing new (no .bak-<run2>)
    assert set(m1) - set(m2) == set()      # nothing gone
    assert not [p for p in m1 if m1[p] != m2.get(p)]   # nothing rewritten
    # Every payload entry, in every home this pass visited, reports the
    # fixed point.
    for r in [r2] + r2["profiles"]:
        assert set(r["unchanged"]) == set(payload)
        assert r["backed_up"] == []


def test_backup_goes_to_plugins_backups_dir(tmp_path):
    """(a) plugins_dir has no .bak-* after install, (b) backup in sibling dir."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    (plugins / "hscc-cluster" / "__init__.py").write_text("MUTATED\n")
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")

    backups = tmp_path / "plugins-backups"
    # (a) no .bak-* entries inside plugins_dir
    assert not list(plugins.glob("*.bak-*"))
    # (b) backup exists under plugins-backups dir
    assert (backups / "hscc-cluster.bak-B").is_dir()
    assert (backups / "hscc-cluster.bak-B" / "__init__.py").read_text() == "MUTATED\n"
    # (c) fresh content in plugins_dir
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_no_backup_leaves_no_backup_anywhere(tmp_path):
    """(d) --no-backup leaves no backup dir and no backup inside plugins_dir."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    (plugins / "hscc-cluster" / "__init__.py").write_text("STALE\n")
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster"], backup=False, ts="B")

    assert res["backed_up"] == []
    assert not list(plugins.glob("*.bak-*"))
    backups = tmp_path / "plugins-backups"
    assert not backups.exists()  # no backup dir created
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_sweep_relocates_planted_bak_out_of_plugins_dir(tmp_path):
    """(e) pre-existing .bak-* entries in plugins_dir are swept to plugins-backups."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")

    # Plant a fake old backup inside plugins_dir
    fake_bak = plugins / "foo.bak-123"
    fake_bak.mkdir()
    (fake_bak / "old.py").write_text("junk\n")

    # Reinstall — sweep runs before the copy loop, even when every entry
    # then hits the t_76bb199c fixed point and is reported unchanged.
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="C")

    backups = tmp_path / "plugins-backups"
    # Planted backup moved out of plugins_dir
    assert not (plugins / "foo.bak-123").exists()
    assert (backups / "foo.bak-123" / "old.py").read_text() == "junk\n"
    # The identical entry reached the fixed point (no re-copy, no backup of
    # its own) — the sweep is independent of per-entry skipping.
    assert res["installed"] == []
    assert res["unchanged"] == ["hscc-cluster"]


def test_reinstalls_are_retain_limited_in_plugins_backups(tmp_path):
    """t_9462260b: plugins-backups/ grew to 3,385 dirs because nothing ever
    pruned them. Five machine-stamped reinstalls must leave keep-N (3), and
    the survivors must be the NEWEST stamps (name-stamp order, not mtime).

    t_76bb199c makes an IDENTICAL tree a true no-op, so each pass mutates the
    deployed file first — a real difference, a real backup — which is exactly
    what the retain limit exists to bound."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    stamps = [f"2026010{i}-000000" for i in range(1, 6)]
    for ts in stamps:
        (plugins / "hscc-cluster").mkdir(parents=True, exist_ok=True)
        (plugins / "hscc-cluster" / "__init__.py").write_text(f"mutated-{ts}\n")
        install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts=ts)

    backups = tmp_path / "plugins-backups"
    left = sorted(p.name for p in backups.glob("hscc-cluster.bak-*"))
    assert left == ["hscc-cluster.bak-20260103-000000",
                    "hscc-cluster.bak-20260104-000000",
                    "hscc-cluster.bak-20260105-000000"]
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_retain_limit_spares_operator_labelled_plugin_backups(tmp_path):
    """A human bookmark in plugins-backups (no machine stamp) must survive the
    retain sweep even when it outnumbers the keep window."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    backups = tmp_path / "plugins-backups"
    backups.mkdir()
    bookmark = backups / "hscc-cluster.bak-pre-v2-migration"
    bookmark.mkdir()
    (bookmark / "__init__.py").write_text("historic\n")

    for ts in (f"2026010{i}-000000" for i in range(1, 6)):
        # t_76bb199c: mutate first — an identical tree is now a no-op; this
        # test is about the backups that a REAL difference creates.
        (plugins / "hscc-cluster").mkdir(parents=True, exist_ok=True)
        (plugins / "hscc-cluster" / "__init__.py").write_text(f"mutated-{ts}\n")
        install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts=ts)

    assert (bookmark / "__init__.py").read_text() == "historic\n"
    assert len(list(backups.glob("hscc-cluster.bak-2026*"))) == 3


def test_non_machine_stamps_are_never_pruned(tmp_path):
    """Existing suites pass ts='A'/'B'/'C'. Those are not machine stamps, so
    the sweep must leave them alone — otherwise this change would silently
    break every caller that uses short test stamps."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    for ts in ("A", "B", "C", "D", "E", "F"):
        # t_76bb199c: a real difference each pass, else the fixed point
        # no-ops the install and no backups are ever created to prune.
        (plugins / "hscc-cluster").mkdir(parents=True, exist_ok=True)
        (plugins / "hscc-cluster" / "__init__.py").write_text(f"mutated-{ts}\n")
        install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts=ts)
    backups = tmp_path / "plugins-backups"
    # 6 installs -> 6 backups (each is a REAL mutation, including the first —
    # mutate-then-install leaves an existing dst every pass); all 6 kept:
    # short stamps are NOT machine stamps, the sweep must leave them alone.
    assert sorted(p.name for p in backups.glob("hscc-cluster.bak-*")) == [
        f"hscc-cluster.bak-{t}" for t in "ABCDEF"]


def test_default_payload_ships_version_marker():
    """The runtime version marker must be shipped so ~/.hermes/plugins/VERSION
    tracks releases instead of going stale."""
    assert "VERSION" in install_payload.DEFAULT_PAYLOAD


def test_default_payload_ships_hscc_project():
    """hscc-project (the relocated flightdeck) must deploy alongside hscc_daemon,
    which imports it as a sibling for the `hscc project ...` verb — otherwise the
    installed CLI's project commands break with 'package not found'."""
    assert "hscc-project" in install_payload.DEFAULT_PAYLOAD
    assert "hscc_daemon" in install_payload.DEFAULT_PAYLOAD


def test_default_payload_ships_hscc_api():
    """hscc-api must deploy alongside hscc_daemon — hscc_daemon/api_cli.py's
    `hscc api` verb locates the server as a SIBLING of hscc_daemon (a fresh
    checkout has hscc-api/ next to hscc_daemon/), so it remains installed and
    the verb does NOT break with 'package not found' on a deployed host."""
    assert "hscc-api" in install_payload.DEFAULT_PAYLOAD
    assert "hscc_daemon" in install_payload.DEFAULT_PAYLOAD


def test_default_payload_ships_media_video_plugin():
    """The fleet's openai_compat video provider must be in the payload (media
    enablement t_ec488ce3), and the extra-dest map must ALSO deploy it at the
    ONE-category level Hermes scans (<plugins>/video_gen/<name>/) — a copy
    buried under install/ is never discovered, so enablement would silently
    no-op."""
    staged = "install/hscc-plugins/video_gen/openai_compat"
    assert staged in install_payload.DEFAULT_PAYLOAD
    assert "video_gen/openai_compat" in install_payload.PAYLOAD_EXTRA_DESTS[staged]


def test_payload_extra_dest_deploys_plugin_at_category_level(tmp_path):
    """Functionally: an entry in PAYLOAD_EXTRA_DESTS lands BOTH at its staging
    path and at the extra dest, with plugin.yaml + __init__.py intact (what
    Hermes discovery keys on)."""
    repo = tmp_path / "repo"
    src = repo / "install" / "hscc-plugins" / "video_gen" / "openai_compat"
    src.mkdir(parents=True)
    (src / "plugin.yaml").write_text("name: openai_compat\nkind: backend\n")
    (src / "__init__.py").write_text("def register(ctx):\n    pass\n")
    plugins = tmp_path / "plugins"

    res = install_payload.install_payload(repo, plugins,
                                          ["install/hscc-plugins/video_gen/openai_compat"])
    assert res["missing"] == []
    for dest in (plugins / "install" / "hscc-plugins" / "video_gen" / "openai_compat",
                 plugins / "video_gen" / "openai_compat"):
        assert (dest / "plugin.yaml").is_file()
        assert (dest / "__init__.py").is_file()
    assert res["installed"] == ["install/hscc-plugins/video_gen/openai_compat",
                                "video_gen/openai_compat"]


def test_default_payload_renames_memori_cloud_and_retires_the_old_name():
    """`memori` must not be a top-level deployed plugin name (t_2ab0eda1).

    A deployed package named `memori` shadows the installed memori SDK for any
    process with the plugins dir on sys.path. The new payload entry is
    `memori_cloud`; the old deployed dir is retired by RETIRED_PAYLOAD.
    """
    assert "memori_cloud" in install_payload.DEFAULT_PAYLOAD
    assert "memori" not in install_payload.DEFAULT_PAYLOAD
    assert install_payload.RETIRED_PAYLOAD["memori"] == "memori_cloud"


def test_renamed_payload_entry_retires_the_stale_deployed_dir(tmp_path):
    """A rename must not leave the old deployed dir side-by-side (t_2ab0eda1).

    install_payload only overwrites destinations it is installing, so without
    retirement the stale `memori/` keeps shadowing the SDK forever. It is MOVED
    to plugins-backups, never deleted — operator data survives.
    """
    repo = _make_repo(tmp_path)
    (repo / "memori_cloud").mkdir()
    (repo / "memori_cloud" / "__init__.py").write_text("new=1\n")
    plugins = tmp_path / "plugins"
    (plugins / "memori").mkdir(parents=True)
    (plugins / "memori" / "__init__.py").write_text("OLD\n")

    res = install_payload.install_payload(
        repo, plugins, ["memori_cloud"], ts="R")

    assert res["retired"] == ["memori.retired.bak-R"]
    assert not (plugins / "memori").exists(), "stale shadow dir survived"
    assert (plugins / "memori_cloud" / "__init__.py").read_text() == "new=1\n"
    assert (tmp_path / "plugins-backups" / "memori.retired.bak-R"
            / "__init__.py").read_text() == "OLD\n"


def test_retirement_does_not_touch_old_dir_without_the_replacement(tmp_path):
    """Non-vacuity: retirement is tied to installing the replacement, not to
    any install pass. A payload without `memori_cloud` must leave `memori/`."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    (plugins / "memori").mkdir(parents=True)
    (plugins / "memori" / "__init__.py").write_text("OLD\n")

    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="R")

    assert res["retired"] == []
    assert (plugins / "memori" / "__init__.py").read_text() == "OLD\n"


def test_payload_extra_dest_backup_flattens_name(tmp_path):
    """A nested dest backs up as ONE flat name in plugins-backups/ (never a
    nested dir — the sweep + prune only see direct children of bak_dir)."""
    repo = tmp_path / "repo"
    src = repo / "install" / "hscc-plugins" / "video_gen" / "openai_compat"
    src.mkdir(parents=True)
    (src / "plugin.yaml").write_text("name: openai_compat\n")
    plugins = tmp_path / "plugins"

    install_payload.install_payload(repo, plugins,
                                    ["install/hscc-plugins/video_gen/openai_compat"], ts="A")
    (src / "plugin.yaml").write_text("name: openai_compat\nversion: 2\n")
    res = install_payload.install_payload(repo, plugins,
                                          ["install/hscc-plugins/video_gen/openai_compat"], ts="B")
    # both the staging dest and the extra dest back up with flattened names
    assert res["backed_up"] == [
        "install__hscc-plugins__video_gen__openai_compat.bak-B",
        "video_gen__openai_compat.bak-B",
    ]
    bak_dir = plugins.parent / "plugins-backups"
    bak_file = bak_dir / "video_gen__openai_compat.bak-B" / "plugin.yaml"
    # backup keeps the PREVIOUS deployed copy (run A's content)
    assert bak_file.is_file() and "version" not in bak_file.read_text()
    # the fresh copy (run B's content) is what lives at the deployed dests
    assert "version: 2" in (plugins / "video_gen" / "openai_compat" / "plugin.yaml").read_text()


def test_install_propagates_to_named_profile_plugin_dirs(tmp_path):
    """Regression (t_9e8732b8): memori_byodb fix deployed only to the root
    ~/.hermes/plugins never reached the profiles that actually load it
    ($HERMES_HOME/plugins per profile). install_payload_profiles must copy into
    every named profile's plugins dir too."""
    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    # Two profiles with a plugins dir; one named profile with no plugins dir
    # (must be skipped, not error).
    for name in ("hscc-orch", "backend-engineer"):
        (root / "profiles" / name / "plugins").mkdir(parents=True)
    (root / "profiles" / "no-plugins").mkdir(parents=True)

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster", "README.md"], ts="A",
        target_profiles=None)  # legacy selector; allowlist rules are pinned below

    # Root home installed.
    assert res["skipped"] is False
    assert (plugins / "hscc-cluster" / "__init__.py").is_file()
    # Both profile plugin dirs got a copy.
    assert (root / "profiles" / "hscc-orch" / "plugins" / "hscc-cluster" / "__init__.py").is_file()
    assert (root / "profiles" / "backend-engineer" / "plugins" / "hscc-cluster" / "__init__.py").is_file()
    # Two profile summaries, both installed.
    assert len(res["profiles"]) == 2
    assert all(p["skipped"] is False for p in res["profiles"])
    # The profile with no plugins dir was skipped (not an error).
    assert not (root / "profiles" / "no-plugins" / "plugins").exists()


def test_named_profile_plugins_dirs_noop_when_plugins_already_profile_scoped(tmp_path):
    """When the target plugins_dir is itself a profile-scoped plugins dir
    (~/.hermes/profiles/<name>/plugins), no profile fan-out is derived — you
    cannot install into your own siblings from inside a profile."""
    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    profile_plugins = root / "profiles" / "hscc-orch" / "plugins"
    profile_plugins.mkdir(parents=True)

    dirs = install_payload._named_profile_plugins_dirs(profile_plugins)
    assert dirs == []


# ── target_profiles allowlist (t_32f97d20, operator decision option 3) ───────
# The rule that ships: DEFAULT_TARGET_PROFILES (the hscc-board seed) when the
# config is silent; an explicit config widens or narrows without a code
# change; "*" means every home. Each rule below has its own named test.

def _seeded_tree(tmp_path, *, with_plugins=("backend-engineer", "hscc-orch"),
                 without_plugins=("worker", "qa", "stranger")):
    """A fake hermes home: some profile homes carry plugins/, some don't.
    Returns (repo, root, plugins_dir)."""
    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    for name in with_plugins:
        (root / "profiles" / name / "plugins").mkdir(parents=True)
    for name in without_plugins:
        (root / "profiles" / name).mkdir(parents=True)
    return repo, root, root / "plugins"


def test_fresh_profile_NOT_written_unless_seeded(tmp_path):
    """THE allowlist rule, negative half (card-named): a profile home that is
    NOT in the target_profiles allowlist must NOT be written and must NOT get
    a plugins/ dir — even though it exists on disk. This is the difference
    from option 1; the 47 payload-less homes stay untouched until seeded."""
    repo, root, plugins = _seeded_tree(tmp_path)

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A",
        target_profiles=["backend-engineer", "worker"],
        hscc_dir=str(tmp_path / "hscc-none"))

    touched = {p["profile"] for p in res["profiles"]}
    assert touched == {"backend-engineer", "worker"}
    assert not (root / "profiles" / "stranger" / "plugins").exists()
    assert not (root / "profiles" / "stranger" / "plugins" / "hscc-cluster").exists()
    assert not (root / "profiles" / "qa").joinpath("plugins").exists()


def test_seeded_missing_profile_IS_created(tmp_path):
    """THE allowlist rule, positive half (card-named): a seeded profile whose
    plugins/ does not exist yet IS created and receives the payload, and the
    per-home summary reports created: true (the payload-less-to-payload flip
    the bootstrap diff must name)."""
    repo, root, plugins = _seeded_tree(tmp_path)

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A",
        target_profiles=["backend-engineer", "worker"],
        hscc_dir=str(tmp_path / "hscc-none"))

    worker = next(p for p in res["profiles"] if p["profile"] == "worker")
    assert worker["created"] is True
    assert (root / "profiles" / "worker" / "plugins" / "hscc-cluster"
            / "__init__.py").is_file()
    # An existing home is written but did not flip: created: false.
    be = next(p for p in res["profiles"] if p["profile"] == "backend-engineer")
    assert be["created"] is False
    # A second run sees the home as already existing — flip counted once.
    res2 = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="B",
        target_profiles=["backend-engineer", "worker"],
        hscc_dir=str(tmp_path / "hscc-none"))
    assert next(p for p in res2["profiles"]
                if p["profile"] == "worker")["created"] is False


def test_main_profile_always_selected_even_when_allowlist_omits_it(tmp_path):
    """t_b312580e: an explicit roster can narrow every OTHER home, but never
    <main>. QA F1 measured a fresh install whose <main> registered zero hscc
    plugins because the seed list did not contain the main profile name."""
    repo, root, plugins = _seeded_tree(
        tmp_path, with_plugins=("backend-engineer",),
        without_plugins=("general", "worker"))

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A",
        target_profiles=["backend-engineer"],
        hscc_dir=str(tmp_path / "hscc-none"))

    assert {p["profile"] for p in res["profiles"]} == {
        "backend-engineer", "general"}
    main = next(p for p in res["profiles"] if p["profile"] == "general")
    assert main["created"] is True
    assert (root / "profiles" / "general" / "plugins" / "hscc-cluster"
            / "__init__.py").is_file()


def test_config_allowlist_without_main_still_reaches_main(tmp_path):
    """The config door agrees with the argument door: a target_profiles.json
    that names other profiles only must not starve the main orchestrator."""
    repo, root, plugins = _seeded_tree(
        tmp_path, with_plugins=("backend-engineer", "general"),
        without_plugins=("worker",))
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    (hscc / "target_profiles.json").write_text(
        '{"target_profiles": ["backend-engineer"]}', encoding="utf-8")

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", hscc_dir=str(hscc))

    assert {p["profile"] for p in res["profiles"]} == {
        "backend-engineer", "general"}
    assert (root / "profiles" / "general" / "plugins" / "hscc-cluster"
            / "__init__.py").is_file()
    assert not (root / "profiles" / "worker" / "plugins").exists()


def test_legacy_empty_allowlist_still_includes_main(tmp_path):
    """Even the legacy [] spelling (only homes that already carry plugins/)
    cannot turn <main> into a payload-less home."""
    repo, root, plugins = _seeded_tree(
        tmp_path, with_plugins=("backend-engineer",),
        without_plugins=("general",))

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", target_profiles=[],
        hscc_dir=str(tmp_path / "hscc-none"))

    assert {p["profile"] for p in res["profiles"]} == {
        "backend-engineer", "general"}
    assert (root / "profiles" / "general" / "plugins" / "hscc-cluster"
            / "__init__.py").is_file()


def test_main_profile_name_is_resolved_through_main_orch_state(tmp_path):
    """The "always main" name is the stored one, not a local 'general'."""
    repo, root, plugins = _seeded_tree(
        tmp_path, with_plugins=("backend-engineer",),
        without_plugins=("captain",))
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    (hscc / "main-orchestrator.json").write_text(
        '{"name": "captain"}', encoding="utf-8")

    assert install_payload.main_profile_name(str(hscc)) == "captain"
    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A",
        target_profiles=["backend-engineer"], hscc_dir=str(hscc))

    assert {p["profile"] for p in res["profiles"]} == {
        "backend-engineer", "captain"}
    assert (root / "profiles" / "captain" / "plugins" / "hscc-cluster"
            / "__init__.py").is_file()


def test_fresh_install_main_payload_after_profile_creation(tmp_path):
    """The bootstrap order in one test: the first payload pass runs before any
    profile exists (generate/orch-all need the installed hscc-roles), then the
    targeted pass reaches the newly created main home with all three plugins.

    This is the card's fresh-install acceptance: no target_profiles.json, a
    temp HERMES_HOME/HSCC_DIR, and <main> ends up with the full cluster payload.
    """
    repo = _make_repo(tmp_path)
    for name in ("hscc-commands", "sparkrun-hermes"):
        (repo / name).mkdir()
        (repo / name / "__init__.py").write_text("x=1\n")
    payload = ["hscc-cluster", "hscc-commands", "sparkrun-hermes"]
    root = tmp_path / "hermes"
    plugins = root / "plugins"

    first = install_payload.install_payload_profiles(
        repo, plugins, payload, ts="A",
        hscc_dir=str(tmp_path / "hscc-none"))
    assert first["profiles"] == []  # no profile existed yet

    # hscc-roles generate/orch-all create the main profile afterwards.
    (root / "profiles" / "general").mkdir(parents=True)

    main = install_payload.install_main_payload(
        repo, plugins, payload, ts="B", backup=False,
        hscc_dir=str(tmp_path / "hscc-none"))
    assert main["profile"] == "general"
    assert main["skipped"] is False and main["created"] is True
    for name in payload:
        assert (root / "profiles" / "general" / "plugins" / name
                / "__init__.py").is_file(), name


def test_main_payload_is_a_noop_when_the_profile_does_not_exist(tmp_path):
    """The targeted pass never fabricates a profile — hscc-roles owns that."""
    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    plugins = root / "plugins"

    res = install_payload.install_main_payload(
        repo, plugins, ["hscc-cluster"], ts="A",
        hscc_dir=str(tmp_path / "hscc-none"))

    assert res["skipped"] is True and res["profile"] == "general"
    assert not (root / "profiles").exists()


def test_target_profiles_star_means_ALL_homes(tmp_path):
    """'*' in config must still mean all (option 1, card-mandated): every
    profile home under profiles/ is written, plugins/ created where absent —
    no code change, config edit only."""
    repo, root, plugins = _seeded_tree(tmp_path)

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", target_profiles=["*"],
        hscc_dir=str(tmp_path / "hscc-none"))

    touched = {p["profile"] for p in res["profiles"]}
    assert touched == {"backend-engineer", "hscc-orch", "worker", "qa",
                       "stranger"}
    for name in touched:
        assert (root / "profiles" / name / "plugins" / "hscc-cluster"
                / "__init__.py").is_file()
    # created flags split exactly by what existed before the run
    assert {p["profile"] for p in res["profiles"] if p["created"]} == {
        "worker", "qa", "stranger"}


def test_empty_target_profiles_keeps_legacy_skip(tmp_path):
    """Explicit [] means the pre-t_32f97d20 behaviour: only homes that ALREADY
    have plugins/ are written; a payload-less home is NOT created. The
    operator's way to turn the allowlist off without deleting the key. Same
    reading through the config door (target_profiles.json: [])."""
    repo, root, plugins = _seeded_tree(tmp_path)
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    (hscc / "target_profiles.json").write_text('{"target_profiles": []}',
                                       encoding="utf-8")

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", hscc_dir=str(hscc))

    touched = {p["profile"] for p in res["profiles"]}
    assert touched == {"backend-engineer", "hscc-orch"}   # pre-card set
    assert not (root / "profiles" / "worker" / "plugins").exists()
    assert not any(p["created"] for p in res["profiles"])
    # the explicit-argument door agrees with the config door
    res2 = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="B", target_profiles=[],
        hscc_dir=str(tmp_path / "hscc-none"))
    assert {p["profile"] for p in res2["profiles"]} == {
        "backend-engineer", "hscc-orch"}


def test_config_absent_key_uses_hscc_board_seed(tmp_path, monkeypatch):
    """No target_profiles.json (or no target_profiles key) -> the DEFAULT_TARGET_PROFILES
    seed ships, NOT all 49 homes and NOT the legacy skip. The seed list itself
    is pinned so a silent edit to DEFAULT_TARGET_PROFILES breaks a test."""
    assert install_payload.DEFAULT_TARGET_PROFILES == (
        "architect", "backend-engineer", "coder", "default", "devops-engineer",
        "ecofire-bc-engineer", "ecofire-bc-orch", "hscc-orch", "ios-engineer",
        "qa", "reviewer", "technical-writer", "worker")

    repo, root, plugins = _seeded_tree(tmp_path)
    hscc = tmp_path / "hscc-empty"
    hscc.mkdir()

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", hscc_dir=str(hscc))

    touched = {p["profile"] for p in res["profiles"]}
    # homes on disk ∩ seed — 'stranger' is not seeded, 'worker' is.
    assert touched == {"backend-engineer", "hscc-orch", "worker", "qa"}
    assert "stranger" not in touched
    assert "target_profiles_error" not in res


def test_config_star_and_list_and_malformed_readings(tmp_path):
    """The config reader's four readings, each named: ['*'] -> all; a list ->
    that allowlist (dedup+sorted); [] -> legacy None; a malformed value ->
    the default seed AND a named config_error (never silently ignored)."""
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    cfg = hscc / "target_profiles.json"

    def write(value):
        cfg.write_text('{"target_profiles": %s}' % __import__("json").dumps(value),
                       encoding="utf-8")

    write(["*"])
    r = install_payload.target_profiles_config(hscc_dir=str(hscc))
    assert r["target_profiles"] == install_payload.TARGET_ALL
    assert r["config_error"] == ""

    write(["worker", "backend-engineer", "worker"])
    r = install_payload.target_profiles_config(hscc_dir=str(hscc))
    assert r["target_profiles"] == ("backend-engineer", "worker")

    write([])
    r = install_payload.target_profiles_config(hscc_dir=str(hscc))
    assert r["target_profiles"] is None  # legacy
    assert r["config_error"] == ""

    write("backend-engineer")  # a bare string, not a list
    r = install_payload.target_profiles_config(hscc_dir=str(hscc))
    assert r["target_profiles"] == install_payload.DEFAULT_TARGET_PROFILES
    assert "target_profiles" in r["config_error"] and "must be a list" in r["config_error"]

    # malformed config must ALSO surface on the install summary, not just the reader
    repo, root, plugins = _seeded_tree(tmp_path)
    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", hscc_dir=str(hscc))
    assert "target_profiles_error" in res


def test_config_file_unreadable_reports_error_and_keeps_seed(tmp_path):
    """Present-but-unreadable target_profiles.json is an environment fault, not 'no
    config': the default seed applies and the error is NAMED (same honesty
    rule install_notifier_mask applies to its own subkey)."""
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    (hscc / "target_profiles.json").write_text("{not json", encoding="utf-8")

    r = install_payload.target_profiles_config(hscc_dir=str(hscc))
    assert r["target_profiles"] == install_payload.DEFAULT_TARGET_PROFILES
    assert "could not read" in r["config_error"]


def test_named_profile_plugins_dirs_legacy_gate_unchanged(tmp_path):
    """Zero-regression pin (card): the selector with no target_profiles still
    yields ONLY homes that already carry plugins/ — the exact pre-card set.
    The allowlist path cannot quietly widen the legacy callers."""
    repo, root, plugins = _seeded_tree(tmp_path)
    dirs = install_payload._named_profile_plugins_dirs(plugins)
    assert [d.parent.name for d in dirs] == ["backend-engineer", "hscc-orch"]


def test_run_tests_sh_covers_every_tested_payload_package():
    """Every deployable python package in DEFAULT_PAYLOAD that ships a tests/
    dir must appear in scripts/run_tests.sh DIRS. This is the drift guard for
    the 2026-09-08 regression where hscc-project shipped in DEFAULT_PAYLOAD but
    was silently absent from DIRS — the runner printed ALL GREEN while the only
    changed package went completely untested. DEFAULT_PAYLOAD is the single
    source of truth (same precedent as check_plugin_payload in
    hscc_daemon/verify.py:959, which loads it by file path for this reason), so
    the two lists can never drift again.

    This guard sees PACKAGES only. It is the narrower of two guards: the
    companion below covers every test dir in the tree, package or not, and is
    the one that would have caught `scripts/tests` and `.github/scripts/tests`
    (neither is in DEFAULT_PAYLOAD, so neither was ever visible from here).
    """
    root = _REPO_ROOT

    # DEFAULT_PAYLOAD is the single source of truth (same reason verify.py loads
    # it by file path rather than re-globbing `hscc-*`).
    payload = install_payload.DEFAULT_PAYLOAD

    # Parse the DIRS=() array out of the actual runner script.
    dirs = _dirs_listed_in_runner()

    for pkg in payload:
        pkg_dir = root / pkg
        # Only deployable python packages that actually ship tests are relevant:
        # non-dirs (docs, assets, VERSION) and testless dirs have nothing to run.
        if pkg_dir.is_dir() and (pkg_dir / "tests").is_dir():
            assert pkg in dirs, (
                f"{pkg} is in install_payload.DEFAULT_PAYLOAD and has "
                f"{pkg}/tests/ but is missing from scripts/run_tests.sh DIRS — "
                f"the runner would silently skip it"
            )


def test_run_tests_sh_covers_every_tested_dir_not_just_packages():
    """The wide version of the guard above: EVERY dir in the tracked tree that
    holds test_*.py must be reachable from scripts/run_tests.sh DIRS — not just
    dirs belonging to a deployable package.

    Why the wide version had to exist: the payload guard above enumerates
    DEFAULT_PAYLOAD, so any test dir that is not a deployed plugin is invisible
    to it, and dirs stayed uncollected behind a green ALL GREEN stamp twice —
    `.github/scripts/tests` (t_9a4b7687) and `scripts/tests` (t_95d864fc, the
    address guard's own 56-case suite among them). Registering each instance
    fixes the sighting; only this assertion prevents the next one.

    The runner resolves each DIRS entry `d` as `<root>/d/tests`, so a test dir is
    reachable iff `rel` ends in `/tests` and everything before that leaf is a
    DIRS entry (entries may be multi-component — `.github/scripts` is one). Any
    other shape (`foo/test/`, `a/b/tests`, a dir not named `tests`) cannot be
    reached by the runner at all, so it is reported too — it needs a new runner
    leg, not a token. Dirs under pytest.ini's norecursedirs are exempt: the
    runner cannot collect them either, so demanding registration is a false
    failure.
    """
    dirs = _dirs_listed_in_runner()
    uncollected = []
    for rel in sorted(_test_dirs_on_tree()):
        if rel.endswith("/tests"):
            entry = rel[: -len("/tests")]
            if entry in dirs:
                continue
        uncollected.append(rel)
    assert not uncollected, (
        "test dir(s) hold test_*.py but are unreachable from "
        "scripts/run_tests.sh DIRS — the runner would print ALL GREEN while "
        f"never running them: {', '.join(uncollected)}. Fix: if the dir is "
        "<top>/tests, add <top> to DIRS in scripts/run_tests.sh; otherwise it "
        "needs its own leg in the runner, since the loop only resolves "
        "$ROOT/<entry>/tests."
    )


def test_test_dir_census_helper_sees_every_registered_leg():
    """Meta-check: the wide guard above passes VACUOUSLY if the census helper
    returns an empty or short set (a bad git glob, a skip-list bug, a moved
    pytest.ini). Assert the helper actually reproduces the runner's own DIRS
    list — every registered entry whose <entry>/tests exists must come back from
    the census, which makes a silently-empty census impossible.
    """
    dirs = _dirs_listed_in_runner()
    census = _test_dirs_on_tree()

    expected = {
        d + "/tests" for d in dirs
        if (_REPO_ROOT / d / "tests").is_dir()
        and next((_REPO_ROOT / d / "tests").glob("test_*.py"), None) is not None
    }
    missing = sorted(expected - census)
    assert not missing, (
        f"_test_dirs_on_tree() failed to report registered test dirs {missing} "
        "— the census is broken, so the wide drift guard would pass vacuously"
    )
    # Sanity: the census is a superset of the registered legs, and the two are
    # equal on a clean tree (every tracked test dir is registered).
    assert census >= expected
    assert census == expected, (
        f"census has unregistered dirs {sorted(census - expected)} — that is "
        "exactly what test_run_tests_sh_covers_every_tested_dir_not_just_packages "
        "fails on; this meta-check must not be where it first surfaces"
    )


# ── GAP-E-1: operator-drift guard (audit E t_f7d94a76) ───────────────────────
# The install used to move the deployed tree to plugins-backups and copytree
# over it with _EXCLUDE as the ONLY filter: an operator patch inside
# ~/.hermes/plugins/ was silently destroyed at bootstrap (audit E flagged it
# for hscc.py / kanban_cli.py / kanban_blocked.py; the same unprotected path
# ran into every profiles/<p>/plugins via install_payload_profiles). These
# tests pin the generalised preserve-to-backup + --force contract.

def _make_drift_repo(tmp_path):
    """repo + deployed tree where ONE deployed file was operator-patched and
    ONE deployed file exists only on the deployed side."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    # operator patch to a shipped file
    (plugins / "hscc-cluster" / "__init__.py").write_text("OPERATOR PATCH\n")
    # operator-only file (payload never ships it)
    (plugins / "hscc-cluster" / "local_hack.py").write_text("mine\n")
    return repo, plugins


def test_drifted_deployed_file_is_preserved_to_backup_and_flagged(tmp_path):
    """Acceptance: a drifted deployed file is preserved-to-backup + flagged."""
    repo, plugins = _make_drift_repo(tmp_path)
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")

    # flagged in the summary, per file, with the backup location
    assert res["drift_detected"] is True
    paths = {d["path"] for d in res["drifted"]}
    assert paths == {"hscc-cluster/__init__.py", "hscc-cluster/local_hack.py"}
    assert all(d["preserved"] for d in res["drifted"])
    assert all(d["backup"] == "hscc-cluster.drifted.bak-B" for d in res["drifted"])

    # the operator's version survives verbatim in the drifted collection
    bak_dir = tmp_path / "plugins-backups"
    assert (bak_dir / "hscc-cluster.drifted.bak-B" / "__init__.py").read_text() \
        == "OPERATOR PATCH\n"
    assert (bak_dir / "hscc-cluster.drifted.bak-B" / "local_hack.py").read_text() \
        == "mine\n"
    # ...and the whole-tree backup still exists untouched (additive guard)
    assert (bak_dir / "hscc-cluster.bak-B" / "__init__.py").read_text() \
        == "OPERATOR PATCH\n"
    # the payload wins the LIVE path: never auto-merge
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"
    assert not (plugins / "hscc-cluster" / "local_hack.py").exists()


def test_force_overwrites_drifted_file_without_preserving(tmp_path):
    """Acceptance: --force (force=True) overwrites and skips the ceremony."""
    repo, plugins = _make_drift_repo(tmp_path)
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster"], ts="B", force=True)

    assert res["drift_detected"] is False
    assert res["drifted"] == []
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"
    bak_dir = tmp_path / "plugins-backups"
    # no drifted collection is written at all; whole-tree backup still runs
    assert not list(bak_dir.glob("*.drifted.*"))
    assert (bak_dir / "hscc-cluster.bak-B").is_dir()


def test_clean_deployed_tree_overwrites_silently(tmp_path):
    """Acceptance: a clean (identical) deployed tree overwrites silently —
    the normal reinstall path must not cry drift. This is also the exact
    scenario the idempotence guard in test_reinstalls_are_retain_limited...
    relies on: five identical reinstalls, zero drift flags."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")

    assert res["drift_detected"] is False
    assert res["drifted"] == []
    bak_dir = tmp_path / "plugins-backups"
    assert not list(bak_dir.glob("hscc-cluster.drifted.*"))
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_drifted_standalone_file_entry_is_preserved(tmp_path):
    """A payload entry that is a single drifted FILE (not a dir) preserves the
    whole old file (the shape-compare branch of _detect_entry_drift)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["README.md"], ts="A")
    (plugins / "README.md").write_text("operator edited the readme\n")

    res = install_payload.install_payload(repo, plugins, ["README.md"], ts="B")
    assert [d["path"] for d in res["drifted"]] == ["README.md"]
    assert (plugins / "README.md").read_text() == "# hscc\n"
    bak = tmp_path / "plugins-backups" / "README.md.drifted.bak-B" / "README.md"
    assert bak.read_text() == "operator edited the readme\n"


def test_dir_replacing_a_file_and_symlink_are_whole_entry_drift(tmp_path):
    """Shape changes (file -> dir, symlink in the way) destroy the whole old
    entry: flagged as one drift record for the entry, preserved wholesale.

    t_f1b0abf8 retune: the record law only trusts a tree it recorded, so the
    scenario starts at version A (payload ships `thing` as a FILE, installed,
    record written) — then B ships a DIR and the deployed file was edited."""
    repo = tmp_path / "repo"
    src = repo / "thing"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("thing v1\n")
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    install_payload.install_payload(repo, plugins, ["thing"], ts="A")

    # version B ships a DIR where a FILE was deployed; operator edited it
    src.unlink()
    src.mkdir()
    (src / "a.py").write_text("payload\n")
    (plugins / "thing").write_text("operator single-file hack\n")
    res = install_payload.install_payload(repo, plugins, ["thing"], ts="B")
    assert [d["path"] for d in res["drifted"]] == ["thing"]
    assert (plugins / "thing" / "a.py").read_text() == "payload\n"
    preserved = (tmp_path / "plugins-backups" / "thing.drifted.bak-B" / "thing")
    assert preserved.read_text() == "operator single-file hack\n"


def test_drift_guard_never_ships_excluded_dirs_as_phantom_drift(tmp_path):
    """__pycache__/tests/pyc in the DEPLOYED tree are not operator work —
    the guard must not flag them (mirrors _ignore exactly)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")
    # runtime noise appears AFTER the first install
    (plugins / "hscc-cluster" / "__pycache__").mkdir()
    (plugins / "hscc-cluster" / "__pycache__" / "x.pyc").write_text("bc")
    (plugins / "hscc-cluster" / "stale.pyc").write_text("bc")

    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")
    assert res["drift_detected"] is False
    assert res["drifted"] == []


def test_drift_guard_applies_inside_profile_plugin_dirs(tmp_path):
    """GAP-E-4 second half: install_payload_profiles must guard EVERY
    profiles/<p>/plugins, and profile drift must surface on the primary
    summary's drift_detected so a caller reading only that key still sees it."""
    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    prof = root / "profiles" / "hscc-orch" / "plugins"
    prof.mkdir(parents=True)

    # first fan-out installs everywhere
    install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", target_profiles=None)
    # operator patches ONLY the profile copy
    (prof / "hscc-cluster" / "__init__.py").write_text("profile-local patch\n")

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="B", target_profiles=None)

    assert res["drift_detected"] is True          # surfaces on the primary
    assert res["drifted"] == []                   # root tree was clean
    prof_summaries = [p for p in res["profiles"] if p.get("drifted")]
    assert len(prof_summaries) == 1
    assert prof_summaries[0]["drifted"][0]["path"] == "hscc-cluster/__init__.py"
    # preserved where it lived — the profile's OWN plugins-backups sibling
    prof_bak = prof.parent / "plugins-backups" / "hscc-cluster.drifted.bak-B" / "__init__.py"
    assert prof_bak.read_text() == "profile-local patch\n"
    # payload wins the live profile path too (no merge)
    assert (prof / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_force_flag_reaches_profile_dirs(tmp_path):
    """--force must clear the guard for the fan-out destinations as well,
    not just the root plugins dir (same opt-in, every destination)."""
    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    prof = root / "profiles" / "hscc-orch" / "plugins"
    prof.mkdir(parents=True)
    install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="A", target_profiles=None)
    (prof / "hscc-cluster" / "__init__.py").write_text("profile-local patch\n")

    res = install_payload.install_payload_profiles(
        repo, plugins, ["hscc-cluster"], ts="B", force=True,
        target_profiles=None)
    assert res["drift_detected"] is False
    assert all(not p.get("drifted") for p in res["profiles"])
    assert not (prof.parent / "plugins-backups").exists() or \
        not list((prof.parent / "plugins-backups").glob("*.drifted.*"))


def test_no_backup_plus_drift_flags_destruction_without_lying_preserved(tmp_path):
    """backup=False destroys old files with NO backup anywhere. The guard
    still detects and still flags — but must honestly report preserved=False,
    never claim a preservation it did not perform."""
    repo, plugins = _make_drift_repo(tmp_path)
    res = install_payload.install_payload(
        repo, plugins, ["hscc-cluster"], backup=False, ts="B")

    assert res["drift_detected"] is True
    assert {d["path"] for d in res["drifted"]} == {
        "hscc-cluster/__init__.py", "hscc-cluster/local_hack.py"}
    assert all(d["preserved"] is False and d["backup"] is None
               for d in res["drifted"])
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_main_cli_flags_drift_with_rc3_and_force_clears_it(tmp_path):
    """The __main__ contract bootstrap.sh consumes: drift => rc 3 + JSON on
    stdout; --force => rc 0, no drifted records. Runs the real CLI module
    against a tmp repo/plugins pair (redirected paths only; the live
    ~/.hermes tree is never touched)."""
    import json
    import subprocess
    import sys

    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    script = pathlib.Path(install_payload.__file__)
    empty_hscc = tmp_path / "hscc-sealed"
    empty_hscc.mkdir()
    env = {**os.environ, "REPO_ROOT": str(repo), "PLUGINS": str(plugins),
           "HSCC_DIR": str(empty_hscc)}  # seal the config read; live ~/.hscc untouched
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)

    run = lambda *flags: subprocess.run(
        [sys.executable, str(script), *flags],
        capture_output=True, text=True, env=env, timeout=120)

    r1 = run()                       # fresh install: clean
    assert r1.returncode == 0, r1.stderr[-800:]
    (plugins / "hscc-cluster" / "__init__.py").write_text("OPERATOR PATCH\n")

    r2 = run()                       # drift: rc 3 + flagged JSON
    assert r2.returncode == 3, f"expected rc 3, got {r2.returncode}: {r2.stderr[-800:]}"
    payload_res = json.loads(r2.stdout)
    assert payload_res["drift_detected"] is True
    assert any(d["path"] == "hscc-cluster/__init__.py" for d in payload_res["drifted"])

    r3 = run("--force")              # --force: rc 0, silent overwrite
    assert r3.returncode == 0, f"--force failed: {r3.stderr[-800:]}"
    forced = json.loads(r3.stdout)
    assert forced["drift_detected"] is False
    assert (plugins / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"


def test_unreadable_deployed_file_counts_as_drift(tmp_path, monkeypatch):
    """Fail-safe: a deployed file we cannot hash is preserved+flagged, not
    silently overwritten (we must not destroy what we could not verify)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="A")

    real_sha = install_payload._sha_file
    deployed_init = (plugins / "hscc-cluster" / "__init__.py").resolve()

    def flaky_sha(path):
        if pathlib.Path(path).resolve() == deployed_init:
            return None  # simulate unreadable deployed file
        return real_sha(path)

    monkeypatch.setattr(install_payload, "_sha_file", flaky_sha)
    res = install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts="B")
    assert "hscc-cluster/__init__.py" in {d["path"] for d in res["drifted"]}


def test_drifted_family_keeps_its_own_retain_window(tmp_path):
    """The drifted collection is its OWN backup family (<label>.drifted), so
    persistent drift cannot eat the whole-tree backup's keep-N window — both
    piles stay self-limiting on their own stamps (t_9462260b discipline)."""
    repo = _make_repo(tmp_path)
    plugins = tmp_path / "plugins"
    stamps = [f"2026010{i}-000000" for i in range(1, 7)]
    for ts in stamps:
        # persistent drift: mutate after every install so every run flags
        install_payload.install_payload(repo, plugins, ["hscc-cluster"], ts=ts)
        (plugins / "hscc-cluster" / "__init__.py").write_text(f"drift {ts}\n")

    bak_dir = tmp_path / "plugins-backups"
    whole = sorted(p.name for p in bak_dir.glob("hscc-cluster.bak-*")
                   if ".drifted." not in p.name)
    drifted = sorted(p.name for p in bak_dir.glob("hscc-cluster.drifted.bak-*"))
    # keep-N (default 3) on EACH family independently, newest stamps survive
    assert len(whole) == 3 and len(drifted) == 3
    assert whole[-1] == "hscc-cluster.bak-20260106-000000"
    assert drifted[-1] == "hscc-cluster.drifted.bak-20260106-000000"


def test_profile_flag_installs_named_home_only(tmp_path):
    """t_20559af9: ``--profile NAME`` fans the payload into ONE named profile home.

    The generation-path gap this closes: ``flightdeck project new`` makes a
    ``<name>-orch`` home AFTER bootstrap, so that home's ``plugins/`` was never
    populated — the orchestrator ran with no memori_byodb / hscc-cluster and the
    REPL warned 'Memory provider ... configured but not installed'. This is the
    single-profile door bootstrap's per-profile fan hands to the lifecycle: it
    installs the SAME payload into <root>/profiles/NAME/plugins, creating it, and
    touches NO other home.
    """
    import json
    import subprocess
    import sys

    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    plugins = root / "plugins"
    plugins.mkdir(parents=True)
    # An unrelated profile home that must NOT be written by a --profile pass.
    other = root / "profiles" / "gateclerk-orch" / "plugins"
    other.mkdir(parents=True)

    script = pathlib.Path(install_payload.__file__)
    empty_hscc = tmp_path / "hscc-sealed"
    empty_hscc.mkdir()
    env = {**os.environ, "REPO_ROOT": str(repo), "HSCC_DIR": str(empty_hscc)}
    env.pop("PLUGINS", None)  # the target is the --hermes-home root, not a stray PLUGINS
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)

    r = subprocess.run(
        [sys.executable, str(script), "--hermes-home", str(root),
         "--profile", "vigil-orch"],
        capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]
    res = json.loads(r.stdout)
    assert res["profile"] == "vigil-orch"
    assert set(res["installed"]) == {"hscc-cluster", "README.md"}

    dest = root / "profiles" / "vigil-orch" / "plugins"
    assert (dest / "hscc-cluster" / "__init__.py").read_text() == "x=1\n"
    assert (dest / "README.md").read_text() == "# hscc\n"
    # caches/tests still excluded on this path
    assert not (dest / "hscc-cluster" / "__pycache__").exists()
    # the other profile home was NOT fabricated with a payload by this run
    assert list(other.iterdir()) == []


def test_profile_and_main_only_are_exclusive(tmp_path):
    """--profile + --main-only is a contradiction: rc 2, nothing written."""
    import subprocess
    import sys

    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    (root / "plugins").mkdir(parents=True)
    script = pathlib.Path(install_payload.__file__)
    empty_hscc = tmp_path / "hscc-sealed"
    empty_hscc.mkdir()
    env = {**os.environ, "REPO_ROOT": str(repo), "HSCC_DIR": str(empty_hscc)}
    env.pop("PLUGINS", None)
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)

    r = subprocess.run(
        [sys.executable, str(script), "--hermes-home", str(root),
         "--profile", "x", "--main-only"],
        capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 2
    assert "mutually exclusive" in r.stderr


def test_profile_rejects_path_separator(tmp_path):
    """A profile name with a separator would escape <root>/profiles — rc 2."""
    import subprocess
    import sys

    repo = _make_repo(tmp_path)
    root = tmp_path / "hermes"
    (root / "plugins").mkdir(parents=True)
    script = pathlib.Path(install_payload.__file__)
    empty_hscc = tmp_path / "hscc-sealed"
    empty_hscc.mkdir()
    env = {**os.environ, "REPO_ROOT": str(repo), "HSCC_DIR": str(empty_hscc)}
    env.pop("PLUGINS", None)
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)

    r = subprocess.run(
        [sys.executable, str(script), "--hermes-home", str(root),
         "--profile", "../escape"],
        capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 2
    assert not (root.parent / "escape").exists()


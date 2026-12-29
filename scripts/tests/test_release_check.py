"""Tests for scripts/release_check.py — the 12-row release gate.

Covers the prior-release tag resolution (t_075ed406 defect 1):

  * without --prior-tag / --prior2-tag the gate takes the TWO newest tags of
    the exact ``vX.Y.Z`` shape below the current tag — never an arithmetic
    guess (v2.23.0 asked for v2.22.99, the 404 reddened gate rows 2 and 3)
  * other tag shapes (``recover/...``, ``apps-v1.4.4``, rc suffixes) are
    never candidates
  * a prior explicitly passed that equals the current tag is REFUSED
"""

import argparse
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "release_check_under_test", REPO / "scripts" / "release_check.py")
assert _spec is not None and _spec.loader is not None
release_check = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = release_check
_spec.loader.exec_module(release_check)


# ── pick_prior_tags: the exact-shape, strictly-below rule ───────────────────

REAL_TAGS = [
    "v2.20.0", "v2.21.0", "v2.22.0", "v2.22.1", "v2.22.2", "v2.23.0",
    "recover/v2.22.2", "recover/2.22.99",
    "apps-v1.4.4", "apps-v1.5.1",
    "v2.22.3-rc1", "v2.23", "v2.23.0.1", "V2.22.2",
]


def test_priors_are_the_two_newest_exact_shape_below_current():
    # The 2.23.0 release case verbatim: the old arithmetic asked GitHub for
    # v2.22.99 and the 404 made the two artifact-comparison rows FAIL.
    assert release_check.pick_prior_tags(REAL_TAGS, "v2.23.0") == (
        "v2.22.2", "v2.22.1")


def test_current_tag_itself_is_never_a_prior():
    # v2.22.2 released, next is v2.22.3: only strictly-below tags qualify.
    tags = ["v2.22.2", "v2.22.1", "v2.22.0"]
    assert release_check.pick_prior_tags(tags, "v2.22.3") == (
        "v2.22.2", "v2.22.1")


def test_other_tag_shapes_are_never_candidates():
    # Only recover/v2.22.2 (wrong shape) sits below v2.22.0 in this set —
    # two exact-shape tags are nowhere near, so the row must fail loud.
    tags = ["v2.22.0", "recover/v2.21.9", "apps-v1.4.4", "v2.21",
            "v2.21.9-rc1", "V2.21.9"]
    with pytest.raises(RuntimeError, match="vX.Y.Z"):
        release_check.pick_prior_tags(tags, "v2.22.0")


def test_order_is_numeric_not_lexicographic():
    tags = ["v2.9.9", "v2.10.0", "v2.10.1", "v2.11.0", "v1.99.99"]
    assert release_check.pick_prior_tags(tags, "v2.11.0") == (
        "v2.10.1", "v2.10.0")


def test_unparsable_current_refuses_with_a_named_stop():
    # A describe-style current (e.g. a detached checkout mid-release) cannot
    # be compared — the operator must name the priors, and the error says so.
    with pytest.raises(RuntimeError, match=r"--prior-tag"):
        release_check.pick_prior_tags(["v2.22.2", "v2.22.1"], "v2.23.0-rc1")


# ── Ctx.tag: the wiring + the refuse-prior-equals-current law ───────────────

def _ctx(tmp_path, **over):
    args = argparse.Namespace(
        workdir=str(tmp_path), cache=str(tmp_path / "cache"),
        current_tag=over.get("current_tag", "v2.23.0"),
        prior_tag=over.get("prior_tag"),
        prior2_tag=over.get("prior2_tag"))
    return release_check.Ctx(args)


def test_ctx_resolves_both_priors_from_the_tag_ladder(tmp_path, monkeypatch):
    monkeypatch.setattr(release_check, "repo_version_tags", lambda: REAL_TAGS)
    ctx = _ctx(tmp_path)
    assert ctx.tag("prior") == "v2.22.2"
    assert ctx.tag("prior2") == "v2.22.1"


def test_ctx_explicit_flags_win_over_the_ladder(tmp_path, monkeypatch):
    monkeypatch.setattr(release_check, "repo_version_tags",
                        lambda: pytest.fail("must not read tags"))
    ctx = _ctx(tmp_path, prior_tag="v2.22.1", prior2_tag="v2.22.0")
    assert ctx.tag("prior") == "v2.22.1"
    assert ctx.tag("prior2") == "v2.22.0"


def test_ctx_refuses_a_prior_equal_to_current(tmp_path):
    ctx = _ctx(tmp_path, prior_tag="v2.23.0")
    with pytest.raises(RuntimeError, match="equals the current tag"):
        ctx.tag("prior")


def test_ctx_refuses_a_prior2_equal_to_current(tmp_path):
    ctx = _ctx(tmp_path, prior2_tag="v2.23.0")
    with pytest.raises(RuntimeError, match="equals the current tag"):
        ctx.tag("prior2")


# ── the run's own folder: gone after green, kept otherwise ──────────────────

def _main_with_rows(monkeypatch, tmp_path, verdicts, *extra):
    def row(verdict):
        def fn(ctx):
            (ctx.workdir / "sandbox").mkdir(exist_ok=True)
            return verdict, ["ran"]
        fn.name = "fake"
        return fn
    monkeypatch.setattr(release_check, "ROWS",
                        {i: row(v) for i, v in enumerate(verdicts, 1)})
    monkeypatch.setattr(release_check, "GATE_ROWS",
                        tuple(range(1, len(verdicts) + 1)))
    monkeypatch.setattr(release_check, "build_fabricated_venv",
                        lambda workdir: workdir)
    base = tmp_path / "base"
    base.mkdir()
    (base / "not-ours").mkdir()
    cache = tmp_path / "cache"
    rc = release_check.main(["--all", "--workdir", str(base),
                             "--cache", str(cache), *extra])
    left = sorted(p.name for p in base.iterdir())
    assert "not-ours" in left and cache.is_dir()
    return rc, [n for n in left if n != "not-ours"]


def test_green_run_removes_only_its_own_folder(monkeypatch, tmp_path):
    assert _main_with_rows(monkeypatch, tmp_path, ["PASS", "PASS"]) == (0, [])


@pytest.mark.parametrize("bad", ["FAIL", "SKIP"])
def test_a_row_that_did_not_pass_keeps_the_folder(monkeypatch, tmp_path,
                                                  capsys, bad):
    rc, left = _main_with_rows(monkeypatch, tmp_path, ["PASS", bad])
    assert rc == 1 and len(left) == 1
    assert left[0] in capsys.readouterr().out


def test_keep_flag_keeps_a_green_run(monkeypatch, tmp_path):
    rc, left = _main_with_rows(monkeypatch, tmp_path, ["PASS"], "--keep")
    assert rc == 0 and len(left) == 1


# ── sandbox files live WHERE THE PRODUCT READS THEM (t_4d99f345) ─────────────
#
# 2.24.0's release check failed rows 7 and 8 although the product was right:
# make_sandbox planted registry.yaml (and row 7's tree.yaml, written via
# sb.registry.parent) under $HOME/flightdeck, while the released commands
# resolve both files from flightdeck's own defaults —
# ~/.flightdeck/registry.yaml, and tree.yaml next to it. HSCC_REGISTRY is read
# by hscc-roles/orchestrators.py only, NEVER by flightdeck, so the env override
# never rescued the rows: they drove `project tree` / `sync-hermes` against a
# registry that did not exist. These tests pin the sandbox to the product's
# constants, so the two can never drift apart again.

def _product_flightdeck_constants():
    """The two DEFAULT_* the released commands resolve file paths from.

    Imported from the real product source (hscc-project is a payload dir, not
    on the scripts leg's path — inserted here, removed after, so no sibling
    test inherits it). Both modules are stdlib + yaml at import time: pure
    constants, no product code runs.
    """
    import sys as _sys
    p = str(REPO / "hscc-project")
    saved = list(_sys.path)
    _sys.path.insert(0, p)
    try:
        from flightdeck.core import registry, tree
        return registry, tree
    finally:
        _sys.path[:] = saved


def test_sandbox_registry_lands_on_the_product_default(tmp_path, monkeypatch):
    """Red the moment the sandbox path and DEFAULT_REGISTRY differ."""
    registry_mod, tree_mod = _product_flightdeck_constants()
    # Cross-check the two product defaults name the same directory before
    # trusting either as the oracle.
    from pathlib import PurePosixPath
    assert (PurePosixPath(tree_mod.DEFAULT_TREE).parent
            == PurePosixPath(registry_mod.DEFAULT_REGISTRY).parent)
    # A child of a row runs with HOME=<sandbox home>, so os.path.expanduser
    # THERE resolves ~ to the sandbox home. Redirect it for the oracle's
    # _expand too — the comparison then asks exactly the product's question:
    # is the planted path the one DEFAULT_REGISTRY points at under this HOME?
    # If make_sandbox ever drifts back to `flightdeck/` (or anywhere else),
    # sb.registry != expected and this goes red.
    venv = tmp_path / "venv"
    venv.mkdir()
    # The shebang guard is a path-LENGTH check for stages that really install
    # a console script; this test only judges path strings, and pytest's
    # tmp_path is far past the 127-byte limit. Lift it HERE, not globally.
    monkeypatch.setattr(release_check, "SHEBANG_LIMIT", 10_000)
    workdir = tmp_path / "sb"
    workdir.mkdir()
    sb = release_check.make_sandbox(workdir, "t", venv, with_gh=False)
    monkeypatch.setenv("HOME", str(sb.home))
    # The file exists exactly where the product's own resolver points, under
    # the sandbox HOME (which the sandbox's child processes run with).
    expected = Path(registry_mod._expand(registry_mod.DEFAULT_REGISTRY))
    assert sb.registry == expected
    assert expected.name == "registry.yaml"
    assert sb.registry.is_file()
    # Row 7 writes its tree via sb.registry.parent — same directory the
    # product reads DEFAULT_TREE from.
    tree = sb.registry.parent / "tree.yaml"
    tree.write_text("version: 1\n", encoding="utf-8")
    assert tree == tree_mod.resolve_tree_path()
    # The env pointer agrees with the file (hscc-roles reads HSCC_REGISTRY;
    # it must name the same file, not a second copy).
    assert sb.env["HSCC_REGISTRY"] == str(sb.registry)
    # Nothing was left at the OLD, never-read spelling.
    assert not (sb.home / "flightdeck").exists()


def test_sandbox_checkout_ships_the_hermes_cli_the_product_imports(tmp_path,
                                                                  monkeypatch):
    """The other half of the same class of bug, measured on the v2.24.0
    artifact: EVERY row that installs the current tag died in its first
    bootstrap with

        HermesSyncError: could not import hermes_cli.projects_db from
        <sandbox>/.hermes/hermes-agent: No module named 'hermes_cli'

    because 2.24.0 fabricated a checkout of README.md + venv, while
    flightdeck.core.hermes_sync._load_projects_db puts HERMES_AGENT_PATH on
    sys.path and imports hermes_cli — a path the doctor's nested-sync row
    walks DURING install. Rows 1-3 stayed green only because they install a
    PRIOR tag, whose doctor has no such row. A real Hermes checkout always
    ships hermes_cli, so the row's fabrication was incomplete.

    This pins the stand-in to the five public calls hermes_sync actually
    makes (grep of the released core/hermes_sync.py: connect,
    find_by_primary_path, set_project_agents, create_project,
    profiles.profile_exists), so it can never rot into a package that imports
    but cannot answer."""
    venv = tmp_path / "venv"
    venv.mkdir()
    monkeypatch.setattr(release_check, "SHEBANG_LIMIT", 10_000)
    workdir = tmp_path / "sb"
    workdir.mkdir()
    sb = release_check.make_sandbox(workdir, "t", venv, with_gh=False)
    pkg = sb.hermes / "hermes-agent" / "hermes_cli"
    assert (pkg / "__init__.py").is_file()

    def _surface(name):
        src = (pkg / name).read_text(encoding="utf-8")
        ns = {}
        exec(compile(src, name, "exec"), ns)   # fixture source: stdlib only
        return ns

    db = _surface("projects_db.py")
    for fn in ("connect", "find_by_primary_path", "set_project_agents",
               "create_project"):
        assert callable(db.get(fn)), f"hermes_cli.projects_db.{fn} missing"
    profiles = _surface("profiles.py")
    assert callable(profiles.get("profile_exists")), \
        "hermes_cli.profile_exists missing"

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

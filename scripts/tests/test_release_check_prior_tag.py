"""Prior-tag resolution for scripts/release_check.py (t_dfc2bc5a).

The 2.24.0 smoke run of the 12-row script (card t_2c5833b4) died on rows
1/2/3/10 at artifact download: the documented default posture
(`--current-tag v2.24.0`, no --prior-tag) let `Ctx.tag("prior")` fall back
to `_bump_tag(cur, -1)`, which AT patch==0 returns the arithmetic sentinel
v<major>.<minor-1>.99 — a tag that has never existed. `acquire_artifact`
then 404s (no tap formula revision for a fabricated tag, no canonical
archive). hscc's own cadence is minor bumps (2.22.1 -> 2.23.0), so the
default was broken for EVERY window, not an edge case.

Law pinned here: prior/prior2 resolve to REAL tags — the 1st/2nd greatest
release tag strictly below current, from `git tag -l 'v*'` — never an
arithmetic patch bump. Too few real tags is a loud RuntimeError naming the
flags, never a fabricated download.

All hermetic: the git tag listing is answered by the same Recorder idiom
as test_release_check_nested14.py; no real repo state is read.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "release_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("release_check_prior_tag",
                                                  str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    # 3.14 @dataclass resolves annotations via sys.modules[cls.__module__] —
    # a path-loaded module must be registered BEFORE exec (same fix as the
    # nested14 loader).
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


rc_mod = _load()


class TagLister:
    """Stands in for release_check.run: answers `git tag -l` with the given
    tag names (deliberately unsorted — the resolver must version-sort),
    rc 0 / empty for everything else."""

    def __init__(self, tags):
        self.tags = list(tags)
        self.calls = []

    def __call__(self, argv, env=None, cwd=None, timeout=900,
                 stdin_empty=True):
        argv = [str(a) for a in argv]
        joined = " ".join(argv)
        self.calls.append(argv)
        if "tag" in argv and "v*" in argv:
            return 0, "\n".join(self.tags) + "\n", "", 0.1
        return 0, "", "", 0.1


MEASURED = ["v2.23.0", "v2.22.1", "v2.22.0", "v2.22.2"]  # git order, not sorted


# ── 1 · the card's pin: real tags, not the sentinel ──────────────────────────

def test_prior_resolves_real_tags_measured_set(monkeypatch):
    # {v2.22.0, v2.22.1, v2.22.2, v2.23.0} — the repo as measured
    # (real prior of v2.23.0 is v2.22.2, prior2 v2.22.1).
    monkeypatch.setattr(rc_mod, "run", TagLister(MEASURED))
    assert rc_mod._prior_release_tag("v2.23.0", 1) == "v2.22.2"
    assert rc_mod._prior_release_tag("v2.23.0", 2) == "v2.22.1"


def test_prior_is_never_the_fabricated_sentinel(monkeypatch):
    # The exact regression: _bump_tag("v2.23.0", -1) == "v2.22.99", a tag
    # that exists nowhere and 404s rows 1/2/3/10.
    monkeypatch.setattr(rc_mod, "run", TagLister(MEASURED))
    assert rc_mod._prior_release_tag("v2.23.0", 1) != "v2.22.99"


# ── 2 · ordering laws ────────────────────────────────────────────────────────

def test_order_is_version_not_lexicographic(monkeypatch):
    # Lexicographically "v2.10.0" < "v2.9.0"; a resolver trusting string
    # order returns the WRONG prior at the 2.9 -> 2.10 crossing.
    monkeypatch.setattr(rc_mod, "run",
                        TagLister(["v2.10.0", "v2.9.0"]))
    assert rc_mod._prior_release_tag("v2.11.0", 1) == "v2.10.0"
    assert rc_mod._prior_release_tag("v2.11.0", 2) == "v2.9.0"


def test_suffix_tags_are_not_release_history(monkeypatch):
    # v2.23.0-rc1 is not a release tag — it must not shadow the real prior.
    monkeypatch.setattr(rc_mod, "run",
                        TagLister(["v2.23.0-rc1", "v2.22.2", "v2.22.0"]))
    assert rc_mod._prior_release_tag("v2.23.1", 1) == "v2.22.2"


# ── 3 · the runbook posture: current is not tagged YET ───────────────────────

def test_prior_before_the_release_tag_is_cut(monkeypatch):
    # README step 1: run the gate with --current-tag = the tag ONCE PUSHED.
    # current itself is not in history yet — resolve strictly below it.
    monkeypatch.setattr(rc_mod, "run", TagLister(MEASURED))
    assert rc_mod._prior_release_tag("v2.24.0", 1) == "v2.23.0"
    assert rc_mod._prior_release_tag("v2.24.0", 2) == "v2.22.2"


# ── 4 · fail loud, never fabricate ───────────────────────────────────────────

def test_too_few_tags_names_the_flags(monkeypatch):
    monkeypatch.setattr(rc_mod, "run", TagLister(["v2.22.0"]))
    try:
        rc_mod._prior_release_tag("v2.23.0", 2)
    except RuntimeError as exc:
        assert "--prior2-tag" in str(exc)
    else:
        raise AssertionError("one real tag must not silently fabricate a prior2")


def test_unparseable_current_fails_loud(monkeypatch):
    monkeypatch.setattr(rc_mod, "run", TagLister(MEASURED))
    try:
        rc_mod._prior_release_tag("main", 1)
    except RuntimeError as exc:
        assert "--prior-tag" in str(exc)
    else:
        raise AssertionError("a non-version current must raise, not guess")


# ── 5 · the default path: Ctx.tag("prior"/"prior2") ──────────────────────────

def _ctx_args(**over):
    d = dict(current_tag="v2.23.0", prior_tag=None, prior2_tag=None,
             workdir=None, cache=None)
    d.update(over)
    return SimpleNamespace(**d)


def test_ctx_tag_prior_default_uses_history(tmp_path, monkeypatch):
    monkeypatch.setattr(rc_mod, "run", TagLister(MEASURED))
    ctx = rc_mod.Ctx(_ctx_args(workdir=str(tmp_path),
                               cache=str(tmp_path / "cache")))
    assert ctx.tag("prior") == "v2.22.2"
    assert ctx.tag("prior2") == "v2.22.1"


def test_ctx_tag_explicit_flags_still_win(tmp_path, monkeypatch):
    lister = TagLister(MEASURED)
    monkeypatch.setattr(rc_mod, "run", lister)
    ctx = rc_mod.Ctx(_ctx_args(prior_tag="v2.20.7", prior2_tag="v2.20.6",
                               workdir=str(tmp_path),
                               cache=str(tmp_path / "cache")))
    assert ctx.tag("prior") == "v2.20.7"
    assert ctx.tag("prior2") == "v2.20.6"
    assert lister.calls == []          # no git walk when pinned by hand

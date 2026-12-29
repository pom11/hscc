"""NESTED 13 doctor rows: tree health, one-writer lock, sync drift.

Design ``docs/design/2026-12-24-nested-projects.md``, Upgrading section:
"the lock says whether it is real — ``doctor``, ``project tree`` and
``project status`` say 'one-writer lock NOT active' with the fix. It is
never implied." These are the doctor halves of that sentence, plus the two
facts a half-done upgrade turns on:

* ``nested tree health`` — is tree.yaml loadable and on a supported
  version? (A broken file is reported, never rewritten; no file is a clean
  "not opted in yet", never a finding.)
* ``one-writer lock`` — is the 0021 dispatch-gate carrier patch actually in
  the Hermes checkout's history? Nothing implies "active" beyond that.
* ``nested sync drift`` — every registry entry, is it present in the shared
  Hermes store with its orchestrator attached? "Nothing changes until they
  opt in" — the row names what a `hscc project sync-hermes` run would
  change, and a green row means the run would write nothing.

All three are WARN-only (fatal=False): doctor is bootstrap's Stage-1 gate
and the design's half-done-upgrade law — nested drift never hard-stops an
install.

Fence: the default targets are the operator's ``~/.flightdeck`` files, the
live Hermes checkout and the shared ``projects.db``, so every check REFUSES
inside a pytest process unless its loader is injected
(``doctor_rows.under_pytest`` — the marker-aware one).

Wiring posture follows doctor_hermes_runtime.py (t_ca46414d): one feature
module, one ``doctor_check`` dispatch keyed on doctor.py's own CHECK_NAME
constants, three registry rows.
"""

import types

import doctor_nested


# ---------------------------------------------------------------------------
# Fakes: flightdeck surface (tree/registry), git history, projects store
# ---------------------------------------------------------------------------

class _FakeTreeError(Exception):
    pass


class _Node:
    def __init__(self, name):
        self.name = name


class _Tree:
    def __init__(self, nodes):
        self.nodes = [_Node(n) for n in nodes]


def _fake_flightdeck(tree=None, tree_error=None, registry_entries=None,
                     raise_registry=None):
    reg = types.SimpleNamespace(
        load_registry=lambda path=None: (
            [_Entry(n, f"/repos/{n}") for n in (registry_entries or [])])
    )

    def load_tree(path, registry_names=None):
        if tree_error is not None:
            raise tree_error
        return tree

    tree_mod = types.SimpleNamespace(
        load_tree=load_tree,
        resolve_tree_path=lambda path=None: "/fake/tree.yaml",
        TreeError=_FakeTreeError,
    )
    return types.SimpleNamespace(registry=reg, tree=tree_mod)


class _Entry:
    def __init__(self, name, repo):
        self.name = name
        self.repo = repo


# ---------------------------------------------------------------------------
# tree health
# ---------------------------------------------------------------------------

def test_tree_missing_is_clean_not_a_finding():
    fd = _fake_flightdeck(tree=None)
    res = doctor_nested.check_tree_health(
        _load_flightdeck=lambda: fd)
    assert res["ok"] is True and res["fatal"] is False
    assert "no tree" in res["detail"]


def test_tree_broken_is_warned_with_a_fix_and_stays_nonfatal():
    fd = _fake_flightdeck(tree_error=_FakeTreeError("unknown node 'ghost'"))
    res = doctor_nested.check_tree_health(
        _load_flightdeck=lambda: fd)
    assert res["ok"] is False and res["fatal"] is False
    assert "ghost" in res["detail"], "the parse error travels verbatim"
    assert res["fix"], "a broken tree must come with a fix, never bare red"


def test_tree_valid_reports_nodes():
    fd = _fake_flightdeck(tree=_Tree(["shop", "checkout"]))
    res = doctor_nested.check_tree_health(
        _load_flightdeck=lambda: fd)
    assert res["ok"] is True
    assert "2" in res["detail"]


def test_tree_fence_refuses_without_a_loader():
    res = doctor_nested.check_tree_health()
    assert res["ok"] is False
    assert "refused inside a pytest process" in res["detail"]


# ---------------------------------------------------------------------------
# one-writer lock state
# ---------------------------------------------------------------------------

def _lock_env(tmp_path, history, subjects_present=True):
    patches = tmp_path / "patches" / "hermes"
    patches.mkdir(parents=True)
    if subjects_present:
        (patches / "0021-feat-kanban-generic-dispatch-gate.patch").write_text(
            "Subject: [PATCH] feat(kanban): generic dispatch gate (the veto "
            "hook before claim)\n")
    hermes = tmp_path / "hermes-agent"
    hermes.mkdir()
    return hermes, patches


def test_lock_missing_from_history_is_red_with_the_fix(tmp_path):
    hermes, patches = _lock_env(tmp_path, ["some other subject"])
    res = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(patches),
        _history=lambda root: ["some other subject"])
    assert res["ok"] is False and res["fatal"] is False
    assert "NOT active" in res["detail"] or "not applied" in res["detail"]
    assert "bootstrap" in res["fix"] and "gateway" in res["fix"], \
        "the fix must name BOTH steps of the design's remedy"


def test_lock_present_in_history_is_green(tmp_path):
    hermes, patches = _lock_env(
        tmp_path, ["feat(kanban): generic dispatch gate (the veto hook "
                   "before claim)"])
    res = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(patches),
        _history=lambda root: ["feat(kanban): generic dispatch gate (the veto "
                               "hook before claim)"])
    assert res["ok"] is True


def test_lock_without_checkout_is_red_not_implied(tmp_path):
    _, patches = _lock_env(tmp_path, [])
    res = doctor_nested.check_lock_state(
        hermes_root=str(tmp_path / "gone"), patches_dir=str(patches),
        _history=lambda root: None)
    assert res["ok"] is False and res["fatal"] is False


def test_lock_fence_refuses_without_history(tmp_path):
    hermes, patches = _lock_env(tmp_path, [])
    res = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(patches))
    assert res["ok"] is False
    assert "refused inside a pytest process" in res["detail"]


# ---------------------------------------------------------------------------
# sync drift
# ---------------------------------------------------------------------------

class _Project:
    def __init__(self, slug, agents, archived=False):
        self.slug = slug
        self.agents = agents
        self.archived = archived
        self.id = slug


def _fake_sync(entries_in_store, existing_profiles=("x-orch", "y-orch"),
               archived=()):
    store = {path: _Project(f"p-{path}", agents,
                            archived=path in archived)
             for path, agents in entries_in_store.items()}

    class _Db:
        closed = False

        def close(self):
            self.closed = True

    def find_by_primary_path(db, path, include_archived=False, profile=None):
        return store.get(path)

    pdb = types.SimpleNamespace(
        connect=lambda: _Db(),
        find_by_primary_path=find_by_primary_path,
    )
    profiles = types.SimpleNamespace(
        profile_exists=lambda name: name in existing_profiles)
    return types.SimpleNamespace(
        _load_projects_db=lambda: pdb,
        _load_profiles=lambda: profiles,
        DEFAULT_PROFILE="default",
    )


def test_sync_no_entries_is_clean():
    res = doctor_nested.check_sync_drift(
        entries=[], _load_sync=lambda: _fake_sync({}))
    assert res["ok"] is True and res["fatal"] is False


def test_sync_in_sync_is_green():
    res = doctor_nested.check_sync_drift(
        entries=[_Entry("x", "/repos/x")],
        _load_sync=lambda: _fake_sync({"/repos/x": ["x-orch"]}))
    assert res["ok"] is True


def test_never_synced_is_not_in_use_and_never_a_warning():
    """"Nothing changes until they opt in": a machine that never ran
    sync-hermes gets a clean row, also when a person has a Hermes project of
    their own on one of the folders."""
    for store in ({}, {"/repos/x": ["someone-else"]}):
        res = doctor_nested.check_sync_drift(
            entries=[_Entry("x", "/repos/x"), _Entry("y", "/repos/y")],
            _load_sync=lambda: _fake_sync(store))
        assert res["ok"] is True, res["detail"]
        assert "not in use" in res["detail"] and res["fix"] == ""


def test_sync_missing_project_is_named_drift():
    res = doctor_nested.check_sync_drift(
        entries=[_Entry("x", "/repos/x"), _Entry("y", "/repos/y")],
        _load_sync=lambda: _fake_sync({"/repos/y": ["y-orch"]}))
    assert res["ok"] is False and res["fatal"] is False
    assert "x" in res["detail"] and "sync-hermes" in res["fix"]


def test_sync_unattached_agent_is_drift():
    res = doctor_nested.check_sync_drift(
        entries=[_Entry("x", "/repos/x"), _Entry("y", "/repos/y")],
        _load_sync=lambda: _fake_sync({"/repos/x": ["someone-else"],
                                       "/repos/y": ["y-orch"]}))
    assert res["ok"] is False
    assert "x-orch" in res["detail"]


def test_sync_archived_foreign_match_is_named_not_hidden():
    res = doctor_nested.check_sync_drift(
        entries=[_Entry("x", "/repos/x")],
        _load_sync=lambda: _fake_sync({"/repos/x": ["x-orch"]},
                                      archived=["/repos/x"]))
    assert res["ok"] is False
    assert "archived" in res["detail"]


def test_sync_missing_orch_is_skipped_not_drift():
    res = doctor_nested.check_sync_drift(
        entries=[_Entry("x", "/repos/x")],
        _load_sync=lambda: _fake_sync({}, existing_profiles=()))
    assert res["ok"] is True, "a skipped entry is not a store drift"
    assert "skip" in res["detail"]


def test_sync_fence_refuses_without_a_loader():
    res = doctor_nested.check_sync_drift(entries=[_Entry("x", "/r/x")])
    assert res["ok"] is False
    assert "refused inside a pytest process" in res["detail"]


# ---------------------------------------------------------------------------
# dispatch + wiring into doctor.py
# ---------------------------------------------------------------------------

def test_doctor_check_dispatches_on_the_name_constants():
    # The tree row's dispatch must run check_tree_health, not the others:
    # its name proves which one fired (uninjected under pytest it refuses,
    # still under the tree row's name).
    res = doctor_nested.doctor_check(tree_row=doctor_nested.CHECK_NAME_TREE)
    assert res["name"] == doctor_nested.CHECK_NAME_TREE


def test_doctor_constants_are_byte_identical_with_the_module():
    import doctor as doctor_mod
    assert doctor_mod._NESTED_TREE_CHECK_NAME == doctor_nested.CHECK_NAME_TREE
    assert doctor_mod._NESTED_LOCK_CHECK_NAME == doctor_nested.CHECK_NAME_LOCK
    assert doctor_mod._NESTED_SYNC_CHECK_NAME == doctor_nested.CHECK_NAME_SYNC


def test_three_rows_are_registered_with_their_seams():
    import doctor as doctor_mod
    rows = {r.key: r for r in doctor_mod.FEATURE_CHECK_ROWS}
    assert "nested_tree_health" in rows
    assert "nested_lock_state" in rows
    assert "nested_sync_drift" in rows
    assert "_nested_tree_check" in doctor_mod._FEATURE_SEAM_NAMES
    assert "_nested_lock_check" in doctor_mod._FEATURE_SEAM_NAMES
    assert "_nested_sync_check" in doctor_mod._FEATURE_SEAM_NAMES


def test_refusal_hooks_name_their_seams():
    import doctor as doctor_mod
    for hook, const in (
        (doctor_mod._refused_nested_tree_check,
         doctor_mod._NESTED_TREE_CHECK_NAME),
        (doctor_mod._refused_nested_lock_check,
         doctor_mod._NESTED_LOCK_CHECK_NAME),
        (doctor_mod._refused_nested_sync_check,
         doctor_mod._NESTED_SYNC_CHECK_NAME),
    ):
        res = hook()
        assert res["name"] == const
        assert res["ok"] is False and res["fatal"] is False
        assert res["fix"]


# ── installed payload: no patches/ folder — the CHECKOUT decides (t_4d99f345) ─
#
# 2.24.0 measured on the operator's brew install: the doctor rows run from the
# ~/.hermes/plugins fan-out, which ships NO patches/ directory, so the lock row
# printed "no 0021-* carrier patch file in
# <plugins-payload>/patches/hermes — the dispatch gate is not shipped here" on a
# runtime whose checkout DID carry the carrier. A missing
# file in the payload is a fact about the payload, never about the gate — the
# row now reads the running checkout and says NOT active / active.
# `_brew_env` below is the real brew layout: an empty payload dir stands in for
# the plugins fan-out, a separate fake checkout stands in for the runtime.

def _brew_env(tmp_path):
    payload = tmp_path / "plugins-payload" / "patches" / "hermes"
    payload.mkdir(parents=True)          # exists, and EMPTY — the fan-out
    hermes = tmp_path / "hermes-agent"
    hermes.mkdir()
    return hermes, payload


def test_lock_installed_payload_with_carrier_is_green_from_checkout(tmp_path):
    hermes, payload = _brew_env(tmp_path)
    carried = ["feat(kanban): generic dispatch gate — the veto hook before "
               "claim"]
    res = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(payload),
        _history=lambda root: list(carried))
    assert res["ok"] is True, res
    assert "not shipped" not in res["detail"], (
        "the 2.24.0 claim must never come back: a payload without patches/ "
        "says nothing about the runtime")
    # Honest about WHICH surface it read.
    assert str(hermes) in res["detail"] and "no patches/" in res["detail"]


def test_lock_installed_payload_without_carrier_says_not_active(tmp_path):
    hermes, payload = _brew_env(tmp_path)
    res = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(payload),
        _history=lambda root: ["feat(kanban): something else entirely"])
    assert res["ok"] is False and res["fatal"] is False
    assert "one-writer lock NOT active" in res["detail"], \
        "the design's law: the lock state is NAMED, never implied"
    assert "not shipped" not in res["detail"]


def test_lock_fallback_prefix_matches_the_em_dash_subject(tmp_path):
    """The checkout's REAL subject carries an em-dash; the fallback literal
    stops before it. A prefix match is what proves the two agree — equality
    would not be stable across `git am`'s subject re-flow anyway."""
    hermes, payload = _brew_env(tmp_path)
    res = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(payload),
        _history=lambda root: ["feat(kanban): generic dispatch gate — the "
                               "veto hook before claim"])
    assert res["ok"] is True, res
    # And the re-flowed (wrapped) rendering of the same subject still counts.
    res2 = doctor_nested.check_lock_state(
        hermes_root=str(hermes), patches_dir=str(payload),
        _history=lambda root: ["feat(kanban): generic dispatch gate"])
    assert res2["ok"] is True, res2

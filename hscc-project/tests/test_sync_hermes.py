"""NESTED 12 laws: `hscc project sync-hermes` — repo entries to the shared
Hermes store.

Design ``docs/design/2026-12-24-nested-projects.md``, part 6 + the card lines:

* ``sync`` writes REPO entries only (registry entries): folder + attached
  orchestrator profile (``<name>-orch``). Umbrella/effort tree nodes are
  never written — the registry, not the tree, is the entry list.
* It matches EXISTING projects by PRIMARY FOLDER. A match is only ever
  ADDED TO (the missing orch agent); it is never renamed, re-boarded,
  re-primaryed, archived, deleted or taken over.
* It NEVER sets a board on a Hermes project — a bound board turns scratch
  cards into worktrees under ``<repo>/.worktrees/``, bypassing the
  configured out-of-tree root (the RISK note; board-link stays OFF).
* Sync twice: no duplicate projects, no board set, foreign projects
  untouched.
* It runs only when a person runs it — the command surface, nothing else.
* An orch profile that does not exist is a NAMED skip (rc 0), never a
  silent drop; a store fault RAISES to rc 1, never dressed as a clean no-op.

The store is reached through ``hermes_cli.projects_db`` ONLY — the public
functions, never raw sqlite, never a hand-opened projects.db. Tests inject a
fake module at ``flightdeck.core.hermes_sync._load_projects_db`` (the
``_load_kanban_db`` stubbing pattern), so no test touches a real
``~/.hermes/projects.db``.
"""

import json

import pytest

from flightdeck.cli import main

REGISTRY_ROWS = """\
projects:
  - name: shop-api
    repo: /repos/shop-api
    board: shop-api
  - name: shop-app
    repo: /repos/shop-app
"""


# --------------------------------------------------------------------------- #
# Fake hermes_cli.projects_db — the PUBLIC functions, in-memory.
# Any write method NOT in the sanctioned set explodes the test.
# --------------------------------------------------------------------------- #

def _norm(path):
    import os

    return os.path.normcase(os.path.normpath(os.path.abspath(str(path).strip())))


class Fault(Exception):
    """A store fault — must propagate, never read as a clean no-op."""


class FakeStore:
    """In-memory stand-in for the shared projects.db (module-shaped)."""

    def __init__(self):
        self.projects = {}   # id -> dict(id, slug, name, primary, folders, agents, board, archived)
        self.calls = []      # (fn, kwargs) audit trail
        self.fault = None    # set to an exception to make a write raise
        self._n = 0

    # -- reads ------------------------------------------------------------ #
    def connect(self, db_path=None):
        return object()

    def _visible(self, profile, include_archived=False):
        return [p for p in self.projects.values()
                if profile in p["agents"] and (include_archived or not p["archived"])]

    def find_by_primary_path(self, conn, path, *, include_archived=False, profile=None):
        key = _norm(path)
        for p in self._visible(profile, include_archived):
            if p["primary"] and _norm(p["primary"]) == key:
                return self._view(p)
        return None

    def get_project(self, conn, id_or_slug, *, profile=None):
        for p in self.projects.values():
            if p["id"] == id_or_slug or p["slug"] == id_or_slug:
                return self._view(p)
        return None

    def list_projects(self, conn, *, include_archived=False, profile=None):
        return [self._view(p) for p in self._visible(profile, include_archived)]

    # -- sanctioned writes -------------------------------------------------- #
    def create_project(self, conn, *, name, slug=None, folders=None, primary_path=None,
                       agents=None, profile=None, **kw):
        self.calls.append(("create_project", {"name": name, "folders": folders,
                                              "primary_path": primary_path,
                                              "agents": agents, "profile": profile,
                                              "extra": kw}))
        if self.fault:
            raise self.fault
        assert "board_slug" not in kw or kw["board_slug"] is None, \
            "sync must NEVER set a board on a Hermes project"
        assert profile is not None and agents and profile in agents, \
            "create_project requires the creating profile attached among agents"
        self._n += 1
        pid = f"p_{self._n:04d}"
        self.projects[pid] = {
            "id": pid, "slug": name.lower(), "name": name,
            "primary": primary_path or (folders or [None])[0],
            "folders": list(folders or []), "agents": sorted(agents or []),
            "board": kw.get("board_slug"), "archived": False,
        }
        return pid

    def set_project_agents(self, conn, project_id, agents, *, profile=None):
        self.calls.append(("set_project_agents", {"project_id": project_id,
                                                  "agents": sorted(agents),
                                                  "profile": profile}))
        if self.fault:
            raise self.fault
        p = self.projects.get(project_id)
        assert p is not None, f"no such project: {project_id}"
        p["agents"] = sorted(agents)
        return self._view(p)

    # -- forbidden writes: ANY call is a law violation ---------------------- #
    def update_project(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.update_project")

    def add_folder(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.add_folder")

    def remove_folder(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.remove_folder")

    def set_primary(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.set_primary")

    def archive_project(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.archive_project")

    def restore_project(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.restore_project")

    def delete_project(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.delete_project")

    def set_active(self, *a, **kw):
        raise AssertionError("sync must NEVER call projects_db.set_active")

    # -- helpers ------------------------------------------------------------ #
    def _view(self, p):
        return _Project(id=p["id"], slug=p["slug"], name=p["name"],
                        primary=p["primary"], agents=list(p["agents"]),
                        board=p["board"], archived=p["archived"])

    def seed(self, *, name, primary, agents, board=None, archived=False):
        self._n += 1
        pid = f"p_{self._n:04d}"
        self.projects[pid] = {
            "id": pid, "slug": name.lower(), "name": name, "primary": primary,
            "folders": [primary], "agents": sorted(agents), "board": board,
            "archived": archived,
        }
        return pid


class _Project:
    """Stand-in for the projects_db.Project dataclass (only what we read)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeProfiles:
    def __init__(self, existing):
        self.existing = set(existing) | {"default"}

    def profile_exists(self, name):
        return name in self.existing


# --------------------------------------------------------------------------- #
# Wiring: fake modules into the seam; registry under tmp_path.
# --------------------------------------------------------------------------- #

@pytest.fixture()
def seam(tmp_path, monkeypatch):
    """Inject fakes at the lazy-import seam; return (store, profiles, argv_prefix)."""
    from flightdeck.core import hermes_sync

    store = FakeStore()
    profiles = FakeProfiles(["shop-api-orch", "shop-app-orch"])
    monkeypatch.setattr(hermes_sync, "_load_projects_db", lambda: store)
    monkeypatch.setattr(hermes_sync, "_load_profiles", lambda: profiles)
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    return store, profiles, ["--registry", str(reg)]


def run_sync(store, projects, profiles, db=None):
    from flightdeck.core import hermes_sync

    return hermes_sync.sync(projects, projects_db=store, profiles=profiles,
                            db=db if db is not None else object())


def entries():
    import io

    from flightdeck.core import registry

    rows = []
    import yaml

    doc = yaml.safe_load(REGISTRY_ROWS)
    for row in doc["projects"]:
        rows.append(registry.Project(name=row["name"], repo=row["repo"],
                                     board=row.get("board")))
    return rows


# --------------------------------------------------------------------------- #
# 1 — creation law: one Hermes project per repo entry, folder + orch, no board.
# --------------------------------------------------------------------------- #

def test_creates_one_project_per_repo_entry(seam):
    store, profiles, _ = seam
    doc = run_sync(store, entries(), profiles)
    creates = [c for c in store.calls if c[0] == "create_project"]
    assert [c[1]["name"] for c in creates] == ["shop-api", "shop-app"]
    assert creates[0][1]["folders"] == ["/repos/shop-api"]
    assert creates[0][1]["primary_path"] == "/repos/shop-api"
    assert creates[0][1]["agents"] == ["shop-api-orch"]
    assert creates[0][1]["profile"] == "shop-api-orch"
    # board NEVER set — not passed, not defaulted to the registry board:
    assert creates[0][1]["extra"].get("board_slug") is None
    assert [r["status"] for r in doc["rows"]] == ["created", "created"]


def test_second_sync_creates_nothing_and_changes_nothing(seam):
    store, profiles, _ = seam
    run_sync(store, entries(), profiles)
    store.calls.clear()
    doc = run_sync(store, entries(), profiles)
    assert store.calls == []                       # idempotent: zero writes
    assert [r["status"] for r in doc["rows"]] == ["unchanged", "unchanged"]
    assert doc["counts"]["created"] == 0


def test_no_duplicate_project_same_primary_path(seam):
    store, profiles, _ = seam
    run_sync(store, entries(), profiles)
    run_sync(store, entries(), profiles)
    assert len(store.projects) == 2


# --------------------------------------------------------------------------- #
# 2 — foreign projects: matched by primary folder, gain ONLY the missing agent.
# --------------------------------------------------------------------------- #

def test_foreign_match_gains_only_the_missing_agent(seam):
    store, profiles, _ = seam
    pid = store.seed(name="mine", primary="/repos/shop-api", agents=["default"])
    doc = run_sync(store, entries(), profiles)
    row = doc["rows"][0]
    assert row["status"] == "attached"
    attach = [c for c in store.calls if c[0] == "set_project_agents"]
    assert attach == [("set_project_agents",
                       {"project_id": pid,
                        "agents": ["default", "shop-api-orch"],
                        "profile": "default"})]
    assert [c for c in store.calls if c[0] == "create_project"
            and c[1]["name"] == "shop-api"] == []
    # foreign project KEEPS its name, folders, board, archived state:
    p = store.projects[pid]
    assert p["name"] == "mine" and p["board"] is None and not p["archived"]


def test_foreign_match_board_never_touched(seam):
    store, profiles, _ = seam
    pid = store.seed(name="mine", primary="/repos/shop-api", agents=["default"],
                     board="old-board")
    run_sync(store, entries(), profiles)
    assert store.projects[pid]["board"] == "old-board"   # kept, never cleared/set


def test_foreign_project_elsewhere_is_untouched(seam):
    store, profiles, _ = seam
    pid = store.seed(name="elsewhere", primary="/repos/other-repo",
                     agents=["default"])
    run_sync(store, entries(), profiles)
    assert store.projects[pid]["agents"] == ["default"]  # no agent added, no call


def test_foreign_agent_already_present_is_unchanged(seam):
    store, profiles, _ = seam
    pid = store.seed(name="mine", primary="/repos/shop-api",
                     agents=["default", "shop-api-orch"])
    doc = run_sync(store, entries(), profiles)
    assert doc["rows"][0]["status"] == "unchanged"
    assert store.projects[pid]["agents"] == ["default", "shop-api-orch"]


def test_archived_match_is_left_alone(seam):
    store, profiles, _ = seam
    pid = store.seed(name="mine", primary="/repos/shop-api", agents=["default"],
                     archived=True)
    doc = run_sync(store, entries(), profiles)
    assert doc["rows"][0]["status"] == "left"
    assert "archived" in doc["rows"][0]["reason"]
    # the archived foreign match is NEVER restored or written to:
    assert [c for c in store.calls if c[0] == "set_project_agents"] == []
    # ...and no second project is created behind it either:
    assert [c for c in store.calls if c[0] == "create_project"
            and c[1]["name"] == "shop-api"] == []
    assert store.projects[pid]["archived"] is True


# --------------------------------------------------------------------------- #
# 3 — named skips and faults.
# --------------------------------------------------------------------------- #

def test_missing_orch_named_skip_does_not_block_others(seam):
    store, profiles, _ = seam
    profiles.existing.discard("shop-app-orch")
    doc = run_sync(store, entries(), profiles)
    by = {r["project"]: r for r in doc["rows"]}
    assert by["shop-api"]["status"] == "created"
    assert by["shop-app"]["status"] == "skipped"
    assert "shop-app-orch" in by["shop-app"]["reason"]   # names WHO is missing
    # the skipped entry wrote nothing:
    assert [c for c in store.calls if c[0] == "create_project"
            and c[1]["name"] == "shop-app"] == []


def test_store_fault_raises_never_a_fake_noop(seam):
    store, profiles, _ = seam
    store.fault = Fault("disk says no")
    with pytest.raises(Fault):
        run_sync(store, entries(), profiles)


def test_registry_order_kept_rows_match_entries(seam):
    store, profiles, _ = seam
    doc = run_sync(store, entries(), profiles)
    assert [r["project"] for r in doc["rows"]] == ["shop-api", "shop-app"]


def test_registry_file_bytes_untouched_by_sync(tmp_path, monkeypatch, capsys):
    """The lane's release law: registry.yaml keeps its bytes across a sync."""
    from flightdeck.core import hermes_sync

    store = FakeStore()
    profiles = FakeProfiles(["shop-api-orch", "shop-app-orch"])
    monkeypatch.setattr(hermes_sync, "_load_projects_db", lambda: store)
    monkeypatch.setattr(hermes_sync, "_load_profiles", lambda: profiles)
    reg = tmp_path / "registry.yaml"
    reg.write_text(REGISTRY_ROWS, encoding="utf-8")
    before = reg.read_bytes()
    rc = main(["--registry", str(reg), "sync-hermes"])
    assert rc == 0
    assert reg.read_bytes() == before


# --------------------------------------------------------------------------- #
# 4 — the command surface: text + --json from the same rows; rc law.
# --------------------------------------------------------------------------- #

def test_cli_text_one_line_per_entry(seam, capsys):
    store, profiles, prefix = seam
    rc = main(prefix + ["sync-hermes"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "shop-api" in out and "shop-app" in out
    assert "created" in out
    # a named skip still exits 0:
    profiles.existing.discard("shop-app-orch")
    capsys.readouterr()
    rc = main(prefix + ["sync-hermes"])
    assert rc == 0
    assert "skipped" in capsys.readouterr().out


def test_cli_json_same_rows_as_text(seam, monkeypatch, capsys):
    store, profiles, prefix = seam
    rc = main(prefix + ["--json", "sync-hermes"])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert [r["project"] for r in doc["rows"]] == ["shop-api", "shop-app"]
    assert [r["status"] for r in doc["rows"]] == ["created", "created"]
    assert doc["counts"] == {"created": 2, "attached": 0, "unchanged": 0,
                             "skipped": 0, "left": 0}
    # board law visible per row:
    assert all(r["board"] is None for r in doc["rows"])


def test_cli_fault_is_rc1_on_stderr(seam, monkeypatch, capsys):
    store, profiles, prefix = seam
    store.fault = Fault("disk says no")
    rc = main(prefix + ["sync-hermes"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "disk says no" in err


def test_sync_hermes_is_the_verb_and_sync_still_is_adopt(seam):
    """The adoption `sync` is NOT displaced: `sync-hermes` is the new verb."""
    from flightdeck.cli import build_parser

    parser = build_parser()
    ns = parser.parse_args(["sync-hermes"])           # new top-level verb
    assert ns.command == "sync-hermes"
    # the adoption `sync` still parses inside its own group, flags intact:
    ns2 = parser.parse_args(["project", "sync", "--apply"])
    assert ns2 is not None

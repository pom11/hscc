"""memory.provider wiring in the bootstrap step (card t_a13e4f18).

Covers ensure_memory_provider_everywhere / _ensure_memory_provider on a
TMP tree only — never the live ~/.hermes. The fixture shapes mirror
today's known fleet state: a root with a memory section lacking a
provider, a foreign-provider profile, an explicit-null provider, and
(TODAY'S REALITY) the ecocloud-bc-orch and probe profiles, which have NO
memory section at all — the section-creation path.
"""
import glob
import os
import os.path

import pytest
import yaml

import enable_plugins as ep

PROFILES = {
    # root: memory section WITHOUT the provider key (the fill case)
    "config.yaml": "# keep me: an operator comment\n"
                   "plugins:\n  enabled: [hscc-cluster]\n"
                   "memory:\n  memory_enabled: true\n",
    # today's real shapes: NO memory section at all
    "ecocloud-bc-orch": "kanban:\n  default_assignee: worker\n",
    "probe": "auxiliary: {}\n",
    # explicit foreign provider — warn, never clobber
    "coder": "memory:\n  memory_enabled: true\n  provider: built-in\n",
    # explicit null — a hole, not a statement — fill it
    "noneprov": "memory:\n  provider: null\n",
}


def _home(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(PROFILES["config.yaml"])
    prof = home / "profiles"
    for name, body in PROFILES.items():
        if name == "config.yaml":
            continue
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(body)
    return home


def _statuses(home, **kw):
    # Keys are the tree-relative path of each CONFIG FILE examined.
    report = ep.ensure_memory_provider_everywhere(home=str(home), **kw)
    return {os.path.relpath(p, str(home)): s for p, s in report.items()}


def test_absent_provider_set_and_created(tmp_path):
    home = _home(tmp_path)
    st = _statuses(home)
    assert st["config.yaml"] == "wired"                # section existed, keys filled
    assert st[os.path.join("profiles", "ecocloud-bc-orch", "config.yaml")] == "created-section"
    assert st[os.path.join("profiles", "probe", "config.yaml")] == "created-section"
    for rel in ("config.yaml", os.path.join("profiles", "probe", "config.yaml")):
        cfg = yaml.safe_load((home / rel).read_text())
        assert cfg["memory"] == {"memory_enabled": True, "provider": "memori_byodb"}


def test_none_provider_filled(tmp_path):
    home = _home(tmp_path)
    st = _statuses(home)
    assert st[os.path.join("profiles", "noneprov", "config.yaml")] == "wired"
    cfg = yaml.safe_load(
        (home / "profiles" / "noneprov" / "config.yaml").read_text())
    assert cfg["memory"] == {"memory_enabled": True, "provider": "memori_byodb"}


def test_foreign_provider_warned_and_untouched(tmp_path, capsys):
    home = _home(tmp_path)
    path = home / "profiles" / "coder" / "config.yaml"
    before = path.read_bytes()
    st = _statuses(home)
    assert st[os.path.join("profiles", "coder", "config.yaml")] == "foreign-provider-warned"
    assert path.read_bytes() == before, "foreign provider file must be byte-stable"
    err = capsys.readouterr().err
    assert "coder" in err and "built-in" in err        # names profile + value
    # a second pass warns again, still zero writes
    st2 = _statuses(home)
    assert st2[os.path.join("profiles", "coder", "config.yaml")] == "foreign-provider-warned"
    assert path.read_bytes() == before


def test_second_run_is_idempotent(tmp_path):
    home = _home(tmp_path)
    _statuses(home)
    after_first = {p: (home / p).read_bytes() for p in
                   ("config.yaml",
                    os.path.join("profiles", "ecocloud-bc-orch", "config.yaml"),
                    os.path.join("profiles", "noneprov", "config.yaml"))}
    st2 = _statuses(home)
    assert set(st2) == {"config.yaml",
                        os.path.join("profiles", "ecocloud-bc-orch", "config.yaml"),
                        os.path.join("profiles", "probe", "config.yaml"),
                        os.path.join("profiles", "coder", "config.yaml"),
                        os.path.join("profiles", "noneprov", "config.yaml")}
    assert all(s == "already-wired" for p, s in st2.items() if "coder" not in p)
    for p, before in after_first.items():
        assert (home / p).read_bytes() == before, f"{p} rewritten on a no-op run"
    # a no-op must not even back up
    baks = glob.glob(str(home / "**" / "*.bak-*"), recursive=True)
    _statuses(home)
    assert glob.glob(str(home / "**" / "*.bak-*"), recursive=True) == baks


def test_dry_run_writes_nothing(tmp_path, capsys):
    home = _home(tmp_path)
    before = {p: (home / p).read_bytes() for p in
              (os.path.join("config.yaml"),
               os.path.join("profiles", "ecocloud-bc-orch", "config.yaml"))}
    rc = ep.main(["--home", str(home), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    for p, data in before.items():
        assert (home / p).read_bytes() == data
    assert "[dry-run] root: would set" in out          # per-action plan line
    # nothing written == no .bak siblings either
    assert glob.glob(str(home / "**" / "*.bak-*"), recursive=True) == []


def test_round_trip_preserves_comments_and_other_keys(tmp_path):
    pytest.importorskip("ruamel.yaml")  # the round-trip writer itself
    home = _home(tmp_path)
    _statuses(home)
    txt = (home / "config.yaml").read_text()
    assert "# keep me: an operator comment" in txt     # comment survived
    cfg = yaml.safe_load(txt)
    assert cfg["plugins"]["enabled"] == ["hscc-cluster"]
    assert list(cfg) == ["plugins", "memory"]         # no key reordering

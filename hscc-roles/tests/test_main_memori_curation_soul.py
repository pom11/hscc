"""The 'Curating memori' SOUL section on the main orchestrator (t_75175f60).

The section is the SOUL half of the memori curation registration gate
(memori_byodb gates the four tools to the bootstrap-named main via the
main_orch resolver). Tests read the GENERATED text — never a deployed
profile under ~/.hermes — and use fixture registries only.
"""

from __future__ import annotations

import pytest

import generator
import orchestrators


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Generator's profile root at a tmp home (never ``~/.hermes``)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(generator.rolelib, "PROFILES_DIR",
                        str(tmp_path / "profiles"))
    return str(tmp_path / "profiles")


def _registry_file(tmp_path):
    import yaml
    doc = {"projects": [
        {"name": "ecofire-app", "repo": "/tmp/ecofire", "board": "ecofire-app"},
    ]}
    p = tmp_path / "registry.yaml"
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return str(p)


def _identity(tmp_path):
    resolved = {"profile": "general"}  # _main_orch_spec reads only 'profile'
    return orchestrators._main_orch_spec(resolved, _registry_file(tmp_path))["identity"]


def test_block_carries_the_section_marker_and_the_grant():
    section = orchestrators.main_memori_curation_block()
    assert section.startswith("## Curating memori")
    # The grant, in the operator's spirit: discard stale, edit wrong,
    # compact duplicates — dry-run first, backup automatic.
    for word in ("discard", "edit", "compact", "dry-run", "backup"):
        assert word in section


def test_block_names_exactly_the_four_curation_tools():
    section = orchestrators.main_memori_curation_block()
    for name in ("memori_byodb_list", "memori_byodb_forget",
                 "memori_byodb_edit", "memori_byodb_compact"):
        assert f"`{name}`" in section, name


def test_generated_main_identity_contains_the_section(tmp_path):
    """The render path carries it: marker present in the generated identity."""
    assert orchestrators.main_memori_curation_block() in _identity(tmp_path)


def test_rendered_soul_carries_the_section(tmp_path, monkeypatch, isolated_home):
    monkeypatch.delenv("HSCC_REGISTRY", raising=False)
    spec = orchestrators._main_orch_spec({"profile": "general"},
                                         _registry_file(tmp_path))
    soul = generator.compose_soul(spec, base_identity="BASE-IDENTITY")
    assert "## Curating memori" in soul


def test_section_is_generic_no_paths_no_hosts():
    section = orchestrators.main_memori_curation_block()
    assert "~/" not in section and "http" not in section


# ── a project orchestrator's spec never carries the section ─────────────────

def test_project_orch_spec_does_not_carry_the_section(tmp_path):
    resolved = orchestrators.resolve_orchestrator(
        "ecofire-app", path=_registry_file(tmp_path))
    spec = orchestrators._project_orch_spec("ecofire-app", resolved)
    assert "## Curating memori" not in spec["identity"]

"""Every generated profile carries the "Finished" rules, and only once."""
import os

import pytest

import generator
import rolelib

HEADING = "## Finished means a person can use it"
LINES = ("**Reachable.**", "**Settable.**", "**Honest when it fails.**",
         "**Safe to run twice.**", "**In the README, same PR.**",
         "**Tested where it counts.**", "**Announced.**")


def _soul(name):
    return generator.compose_soul(
        {"name": name, "identity": "You work.\n", "preload_skills": []}, "BASE")


@pytest.mark.parametrize("name", ["general", "demo-orch", "coder", "a-role-made-today"])
def test_every_kind_of_profile_gets_the_list_once(name):
    soul = _soul(name)
    assert soul.count(HEADING) == 1
    for line in LINES:
        assert soul.count(line) == 1


def test_orchestrators_own_the_whole_project_view():
    for name in ("general", "demo-orch"):
        assert "hscc project gaps" in _soul(name)
        assert "`README:` line" in _soul(name)
    assert "hscc project gaps" not in _soul("coder")


def test_workers_never_touch_the_live_system():
    assert "never upgrades, restarts or reconfigures the live system" in " ".join(
        _soul("coder").split())


@pytest.mark.parametrize("role,words", [
    ("reviewer", "a user cannot get at"),
    ("qa", "the way a user would"),
    ("technical-writer", "you run it or open it"),
    ("doc-writer", "no document names"),
    ("release-engineer", "hscc project gaps"),
    ("architect", "how a user reaches the feature"),
    ("product-manager", "how a user finds the feature"),
])
def test_the_roles_that_catch_it_say_so(role, words):
    spec = rolelib.load_spec(os.path.join(rolelib.ROLES_DIR, f"{role}.yaml"))
    assert words in " ".join(spec["identity"].split())


def test_orchestrators_choose_between_card_and_subagent():
    for name in ("general", "demo-orch"):
        soul = " ".join(_soul(name).split())
        assert soul.count("Card or subagent: you decide") == 1
        assert "does this work have to outlive this session?" in soul
        assert "own branch in its own folder, never in the main checkout" in soul
        assert "read-only, bounded" not in soul
    assert "Card or subagent" not in _soul("coder")

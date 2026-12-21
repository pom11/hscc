"""Profile-lifecycle hooks must exist and never raise (MT-6, t_8f4da1a3).

Reproduced from the general-profile ``gateway.error.log``: every profile
creation with ``memory.provider=memori_byodb`` selected logged

    hermes_cli/profiles.py:1422
        notify_memory_provider(profile_dir, lambda p: p.on_profile_created(canon, str(profile_dir)))
    AttributeError: 'MemoriBYODBMProvider' object has no attribute 'on_profile_created'

(same shape at profiles.py:2280 for ``on_profile_renamed``). The exception is
swallowed by ``notify_memory_provider``'s best-effort except, so it never
broke profile creation — it just poisoned the log on every create/rename and
meant the provider silently opted out of the lifecycle surface.

These tests call the hooks with the call sites' EXACT shapes and assert no
raise. They are hermetic: no config, no DB, no SDK.

sys.path hygiene (reviewer-measured, MT-6): never put ``~/.hermes/plugins``
itself on ``sys.path`` in a test — its ``google/`` sibling plugin is a REGULAR
package (has ``__init__.py``) and shadows the ``google`` namespace package, so
``google.protobuf`` (pulled in by the memori SDK chain) resolves into
``~/.hermes/plugins/google`` and dies. This suite imports through the
conftest's PLUGIN_DIR-parent only, and the assertions below pin that the
provider was resolved from THIS repo copy, never from the live plugins root.
"""

from __future__ import annotations

import inspect
import os
import sys

import pytest

from memori_byodb import MemoriBYODBMProvider


def test_provider_imported_from_repo_copy_not_plugins_root():
    """Pin the sys.path hygiene the suite depends on: the module under test is
    this repo's copy, not a deployed ``~/.hermes/plugins`` copy (whose
    ``google`` sibling would shadow google.protobuf at runtime-import time)."""
    import memori_byodb

    plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert os.path.samefile(os.path.dirname(memori_byodb.__file__), plugin_dir)
    plugins_root = os.path.expanduser("~/.hermes/plugins")
    assert plugins_root not in [os.path.normpath(p) for p in sys.path]


@pytest.mark.parametrize(
    "hook, args",
    [
        # hermes_cli/profiles.py:1422 — lambda p: p.on_profile_created(canon, str(profile_dir))
        ("on_profile_created", ("new-orch", "/tmp/hermes-home-under-test")),
        # hermes_cli/profiles.py:2280 — lambda p: p.on_profile_renamed(old_canon, new_canon, str(new_dir))
        ("on_profile_renamed", ("old-orch", "new-orch", "/tmp/hermes-home-under-test")),
    ],
)
def test_profile_lifecycle_hook_exists_and_is_a_noop(hook, args):
    """The hermes call sites call these positionally on a FRESHLY LOADED,
    UNINITIALIZED instance (notify_memory_provider loads via
    load_memory_provider and never calls initialize()). The pre-fix provider
    raised AttributeError at exactly this call shape."""
    provider = MemoriBYODBMProvider()  # no client, no initialize — hermes's shape
    getattr(provider, hook)(*args)     # pre-fix: AttributeError


def test_hooks_match_hermes_base_class_signatures():
    """The duck-typed provider's hooks must stay call-compatible with the
    hermes base class (agent/memory_provider.py) whose stubs a subclass would
    have inherited — same positional parameter names and count, so a hermes
    that ever starts passing by name cannot break us."""
    base = {"on_profile_created": ["profile_name", "hermes_home"],
            "on_profile_renamed": ["old_name", "new_name", "hermes_home"]}
    for hook, params in base.items():
        assert hasattr(MemoriBYODBMProvider, hook), hook
        got = [p for p in inspect.signature(getattr(MemoriBYODBMProvider, hook)).parameters
               if p != "self"]
        assert got == params, f"{hook}: {got} != {params}"

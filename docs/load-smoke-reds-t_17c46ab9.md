# 2.23.0 load smoke — from-red ledger (PR #1118)

The three run-red faces `scripts/plugin_load_smoke.py` surfaced while it was
brought to green on a pristine `hermes-agent` v1.1.0 clone, recorded as
2.23.0 integration knowledge (card t_17c46ab9).

**Headline: all three reds were the rig, not a plugin.** No plugin failed to
load against v1.1.0, and no red was caused by a v1.1.0 change. What each red
*was* an assumption of, per row.

| # | Run | Symptom | Root cause | Fix location |
|---|-----|---------|------------|--------------|
| 1 | run-3 | memori deps step reports `has_sdk False` after an apparently successful sync+install | The venv was built with a bare `uv sync --frozen --no-dev` — **not the runtime posture**. PM builds payload venvs `--frozen --all-packages --all-extras` minus the clone's own `[tool.hermes] opt-in-extras` (`pm/features.py`, `pm/environment.py`); the bare sync carries no `botocore`, which `memori/llm/invoke/invoke.py:6` imports unconditionally → the SDK check reports False. An assumption of our rig about how PM builds venvs — not a v1.1.0 change, and memori's PINS needed no change (botocore arrives via the runtime extras closure). | `scripts/plugin_load_smoke.py` — `_opt_in_extras` (reads the opt-in set from the clone's own pyproject) + `_sync_argv` (mirrors the PM drive); commit `06c0863a37`. |
| 2 | run-3 | All three plugin loads die with `TypeError: function() argument 'code' must be code, not str` | The side-effect tripwires replaced the *class* targets `socket.socket` / `subprocess.Popen` with plain **functions**. stdlib inherits some of these names at import time — `ssl.py` does `class SSLSocket(socket)`, and asyncio drags ssl in on every plugin load — and inheriting from a function is fatal. Looked like all three plugins broken; the rig was. A pure rig bug: neither a plugin assumption nor a v1.1.0 change. | `scripts/plugin_load_smoke.py` — `_trip_class`: class targets are now SUBCLASSED with a recording/blocking `__init__`; the STRICT tripwire (hscc_daemon) still bites by name; commit `06c0863a37`. |
| 3 | run-4 | memori's load dies with `'Tripwiresocket' object has no attribute '_io_refs'` | The neutralized (record-only) `__init__` broke *use*: memori's import chain reaches urllib3 (via botocore), whose module-level IPv6 probe (`urllib3/util/connection.py`) constructs and immediately closes a real socket at import time. The rig had assumed no socket is constructed during any plugin's import; that assumption only surfaced via memori's dep chain, but the defect stayed rig-side. Fixed by letting non-STRICT trips call through instead of neutralize. | `scripts/plugin_load_smoke.py` — `_trip_class._record`: non-STRICT trips RECORD **and** call through via `base.__init__`; STRICT still refuses by construction; commit `f2d460e5a6`. |

All three are pinned red-first in `scripts/tests/test_plugin_load_smoke.py`
(6 tests, each driven through the real embedded probe source against a stub
loader that reproduces the failure shape).

Two earlier faces, same smoke, kept for completeness:

- **Tag identity** (attempt-1 run): `git describe --tags --exact-match`
  answered with the canary tag — the v1.1.0 release commit carries three
  names (release/rc/canary) and describe picks by its own precedence. Clone
  identity is now SHA equality + detached + porcelain-clean, per-name
  agnostic: `ensure_clone`, commit `631b128ff9`.
- **memori PINS missing protobuf** (dependency probe, not a load run):
  v1.1.0 ships no protobuf while the memori chain imports it — the one
  genuine v1.1.0-vs-plugin gap found; fixed in the owning seam,
  `hscc-bootstrap/ensure_memori_sdk.py` PINS (`protobuf==6.33.6`), commit
  `6c3e054280`, comment truth pinned by `5f02d9dd23`.

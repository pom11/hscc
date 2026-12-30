"""The ONE validated reader for daemon guard env knobs (audit 2026-12-28, finding 8).

THE FAILURE THIS CLOSES
-----------------------
Forty-odd module-level guard tunables parsed with a bare ``int()``/``float()``
around ``os.environ.get()`` **at import**. Environment values are operator-
typed strings, and one bad value — a minutes suffix on a seconds knob, a
trailing space, anything ``int()`` rejects — raised straight out of module
import. The blast radius was never one guard: ``health.py`` is imported by
``daemon_ops``, so a single mistyped ``HSCC_`` name crash-looped the WHOLE
daemon, every guard and stream with it. A setting that can be *set* can be
mis-set; a knob whose typo budget is "the cluster stops supervising itself"
is not a knob, it is a landmine.

THE LAW
-------
A bad value is a bad value: the default stands, and ONE clear log line names
the setting, the rejected text, and the default kept. Never a silent swallow
(the repo has already learned that lesson twice: the cron-cadence readers that
``except: val = 0`` with no log make a mistuned guard invisible), and never a
crash. Call sites become::

    VLLM_LOAD_GRACE_MINUTES = guard_env.read_int("HSCC_VLLM_LOAD_GRACE_MINUTES", 20)

and a plist can no longer stop the daemon by accident.

NON-FINITE IS BAD
-----------------
``float("nan")`` and ``float("inf")`` PARSE. A nan threshold disables every
comparison that uses it — every such comparison is False, so a guard with a
nan limit never fires AND never errors, the perfect silent failure. Non-finite
values are rejected exactly like ``"60s"`` is.

WHY NOT A SCHEMA LAYER
----------------------
Stdlib-only, one pair of functions, zero registry: the call site keeps
name, default and units in one readable line, and the docs coverage test
(docs/ops/daemon-config.md) reads the call sites directly. A registry would
be a second place the truth lives.

STDLIB-ONLY AT MODULE SCOPE (import hygiene, not taste)
-------------------------------------------------------
This module is imported by modules that ``verify.py`` and friends load
standalone by path, and by anything that imports ``hscc_daemon.health`` —
which imports the package ``__init__``, which imports ``daemon_ops``. An
import-time ``from .daemon_ops import log`` HERE would re-enter a half-built
``daemon_ops`` whenever a guard module loads while ``daemon_ops`` itself is
still initializing (a bare-script run is exactly that shape), and a
partially-initialized sibling is how import cycles kill daemons. So the log
is bound LAZILY, on first warn only, with a stderr fallback.
"""

import math
import os
import sys

_LOG = None  # resolved once on first warn; None = not yet tried


def _warn(name, raw, default, kind, log_fn=None):
    """Log ONE line naming the setting and keep the default. Never raises."""
    msg = (f"guard setting {name}={raw!r} is not a valid {kind} — "
           f"keeping default {default}")
    fn = log_fn
    if fn is None:
        global _LOG
        if _LOG is None:
            try:
                from .daemon_ops import log as _daemon_log
                _LOG = _daemon_log
            except Exception:
                _LOG = False  # no daemon log on this path: stderr from here on
        fn = _LOG if callable(_LOG) else None
    if fn is not None:
        try:
            fn(msg, "WARN")
            return
        except Exception:
            pass
    try:
        print(f"WARN: {msg}", file=sys.stderr)
    except Exception:  # pragma: no cover — stderr itself gone
        pass


def _raw(name, env):
    raw = (os.environ if env is None else env).get(name)
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip()


def read_float(name, default, *, env=None, log_fn=None):
    """float(os.environ[name]), or `default` + one WARN when the text lies."""
    raw = _raw(name, env)
    if raw is None:
        return float(default)
    try:
        val = float(raw)
    except ValueError:
        _warn(name, raw, default, "number", log_fn=log_fn)
        return float(default)
    if not math.isfinite(val):
        _warn(name, raw, default, "finite number", log_fn=log_fn)
        return float(default)
    return val


def read_int(name, default, *, env=None, log_fn=None):
    """int(os.environ[name]), or `default` + one WARN when the text lies.

    Strict like the ``int()`` it replaces: a fractional text ("2.7") is
    REJECTED, never silently truncated. "2.0" is accepted — a float spelling
    of a whole value carries no information loss, and the config plane
    already stores some of these names as floats.
    """
    raw = _raw(name, env)
    if raw is None:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        val = float(raw)
    except ValueError:
        _warn(name, raw, default, "integer", log_fn=log_fn)
        return int(default)
    if not math.isfinite(val) or val != int(val):
        _warn(name, raw, default, "integer", log_fn=log_fn)
        return int(default)
    return int(val)

"""Pin Hermes settings whose DEFAULT changed in v1.1.0 — never inherit silently.

v1.1.0 changed four default behaviors that are wrong for an unattended HSCC
fleet. None of them are wrong *loudly*: a config.yaml that predates the
upgrade simply has no key, which means "use the new default". This module
writes the value we want EXPLICITLY so an upstream default flip can never
change fleet behavior under us. Measured against a pristine v1.1.0 tree
(``hermes_cli/config_defaults.py`` at tag ``v1.1.0``):

  display.prompt_suggestions  (default True)  False — a model call per reply
  plugins.auto_apply          (default True)  False — our plugins are pinned by hscc
  cron.proactive              (default True)  False — cron runs only what we ask
  goals.max_turns             (default 250)   20    — fleet decision (HF-01 row 4,
                                                      2.24.0): the 250-turn budget is
                                                      NOT fleet policy; 20 stays,
                                                      pinned so no upstream default
                                                      moves it silently

Discipline, identical to the config-wiring stage this runs beside:

  * a key that is PRESENT is an operator's decision — never rewritten, even
    when it contradicts our pin;
  * a ``config.yaml`` that does not exist is Hermes' to create — reported as
    NOT WIRED, never fabricated (a fresh home gets pinned on the next run);
  * the home tree is derived from the explicit argument, NEVER from ambient
    ``HERMES_HOME`` (the t_267f9d88 class: a dispatched worker carries a
    profile-scoped home and an env-derived sweep would rewrite the live tree);
  * a file is backed up and rewritten only when something actually changes,
    so a re-run is a byte-for-byte no-op.
"""
import argparse
import os
import sys

import _theme

try:
    import backup_util
except ImportError:  # pragma: no cover - import-path robustness only
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import backup_util

# Dotted section.key -> the value HSCC pins when the key is ABSENT. The order
# is the print order; the table itself is the law (pinned by test).
PINNED = {
    "display.prompt_suggestions": False,
    "plugins.auto_apply": False,
    "cron.proactive": False,
    # HF-01 row 4 (2.24.0): the fleet KEEPS 20. Upstream raised its default to
    # 250; a 60-turn trial on one orch runs only as an explicit per-operator
    # override (never a shipped value), see docs/hermes-features-01-evidence.md.
    "goals.max_turns": 20,
    # HF-01 row 5: the many-helper-agents QUEUE is `delegation.max_tasks_per_call`
    # (0 = the per-batch concurrency limit only; raise it to queue extra tasks).
    # ABSENT == 0 == queue off, but that silently inherits any future upstream
    # default; the fleet ships it OFF explicitly — a queue is not exercised
    # against the 10/3 dispatch caps (kanban.max_in_progress=10 /
    # max_in_progress_per_profile=3), and "must respect the 10/3 caps, else off"
    # has not been proven on this cluster. An operator trial sets it per home.
    "delegation.max_tasks_per_call": 0,
    # HF-01 row 2: background long-chat summaries are USEd (card decision);
    # `compression.prepare_ahead` True is the v1.1.1 switch. It happens to be
    # the upstream default TODAY — naming it is exactly the pin's point, so an
    # upstream default flip can never silently turn the fleet's background
    # summaries off. (Extra-load measurement: docs/hermes-features-01-evidence.md.)
    "compression.prepare_ahead": True,
    # HF-01 row 7: language servers stay OFF in shipped config (upstream
    # default is already False since they shipped opt-in). The Dart/Python
    # worker trial runs per operator home with memory measured on the Mac —
    # never a fleet-wide flip.
    "lsp.enabled": False,
}


def _pin_one(path):
    """Pin the absent keys in ONE config.yaml. Returns the dotted keys added
    or converted, or None when the file is not ours to touch (missing,
    unreadable, not a mapping, or a pinned section is a non-mapping the
    operator authored)."""
    import yaml
    try:
        with open(path) as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        return None                      # unreadable/corrupt: Hermes' problem
    if not isinstance(cfg, dict):
        return None
    added = []
    for dotted, value in PINNED.items():
        section, key = dotted.split(".", 1)
        if section in cfg and not isinstance(cfg[section], dict):
            continue                     # operator wrote a scalar there: hands off
        holder = cfg.setdefault(section, {})
        if key in holder:
            continue                     # explicit already — operator wins
        holder[key] = value
        added.append(dotted)
    # One-time correction (PR #1144 review, 2.24.0): the 2.23.0 release of this
    # stage wrote goals.max_turns = 250 (its then-default, made explicit) into
    # every home that had NO value, and the fill-when-absent law above would
    # never touch those again. EXACTLY 250 is that 2.23.0 stamp — not an
    # operator number — so it converts once to the fleet value (20), reported
    # like a pin: file backed up, the conversion named on the stage line. Any
    # other number (60 from a trial included) is an operator statement: stays.
    goals = cfg.get("goals")
    if isinstance(goals, dict) and goals.get("max_turns") == 250:
        goals["max_turns"] = PINNED["goals.max_turns"]
        added.append("goals.max_turns (250->20)")
    if not added:
        return []
    backup_util.backup_file(path)
    with open(path, "w") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
    return added


def sweep(home):
    """Pin the whole home tree — ROOT plus every ``profiles/<name>`` — that
    already has a config.yaml. Returns ``{path: [added keys]}``, empty in the
    steady state. ``home`` is REQUIRED and used as given; it is walked through
    ``backup_util._hermes_root`` so a profile-scoped value still sweeps from
    the install root (the same resolution the config-wiring stage uses).
    """
    root = backup_util._hermes_root(os.path.expanduser(str(home)))
    targets = [os.path.join(root, "config.yaml")]
    profiles_dir = os.path.join(root, "profiles")
    if os.path.isdir(profiles_dir):
        for name in sorted(os.listdir(profiles_dir)):
            targets.append(os.path.join(profiles_dir, name, "config.yaml"))
    results = {}
    for path in targets:
        if not os.path.isfile(path):
            continue                     # Hermes owns fresh home creation
        added = _pin_one(path)
        if added:
            results[path] = added
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Pin v1.1.0 changed-default settings explicitly in a Hermes "
                    "config tree (absent keys only; operator values are never "
                    "rewritten).")
    parser.add_argument("--home", default=None,
                        help="explicit Hermes home to pin, used as given "
                             "(default: $HERMES_HOME resolved to the Hermes "
                             "ROOT, else ~/.hermes)")
    args = parser.parse_args(argv)
    home = args.home if args.home is not None else (
        os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))
    results = sweep(home)
    if not results:
        root = backup_util._hermes_root(os.path.expanduser(home))
        if not os.path.isfile(os.path.join(root, "config.yaml")):
            body = (f"NOT WIRED: no config.yaml under {root} — Hermes creates "
                    f"it on first run; re-run once it exists")
        else:
            body = f"settings already pinned (no change): {root}"
    else:
        total = sum(len(a) for a in results.values())
        first = next(iter(results.values()))
        body = (f"settings pinned: {len(results)} config(s), {total} key(s) "
                f"[{', '.join(first)}]")
    if sys.stdout.isatty():
        _theme.make_console().print(_theme.panel("bootstrap", _theme.escape(body)))
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())

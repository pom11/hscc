#!/usr/bin/env python3
"""HSCC Roles — author + generate role-specialized Hermes profiles.

Usage: hscc-roles <command> [args]

Every profile-WRITING command takes ``--hermes-home DIR`` to name the home it
must write. That flag is an ASSERTION, not a hint: it points the process at DIR
and then verifies hermes' own resolver agrees, refusing (exit 2, nothing written)
when it does not. Setting ``HERMES_HOME`` yourself is not enough — hermes returns
the LIVE root for any HERMES_HOME that resolves under ``~/.hermes``
(hermes_constants._hermes_root_of), so a throwaway home inside the live tree
(which is where Hermes scratch dirs live) silently writes the operator's tree.
Tests and CI use the flag; they never have to relocate HOME to be safe.

Commands:
  generate [--hermes-home DIR]
                           Build/refresh all role profiles from roles/*.yaml
                           (the legacy cluster-wide role is generated retired
                           in favour of the stored main orchestrator)
  create <name> <desc...>  Author a new role spec from a description AND report
                           what git must do to keep it: an untracked spec is
                           deleted by the next re-sync of the deployed plugin dir
                           while the profile it minted survives (t_f2630ca3)
  list                     List role specs and whether their profile exists, then
                           census spec coverage — a worker-signature profile with
                           no spec fails the command (exit 1, the same condition
                           the hscc-roles leg asserts); a spec missing from
                           `git ls-files` is a warning
  validate                 Validate every role spec (load + required fields)
  autonomy [on|off]        Show or set the fleet autonomy flag
  orch <project|general> [--registry P] [--hermes-home DIR]
                           Ensure a project's orchestrator profile exists
                           (idempotent) and print its resolved identity
  orch-all [--registry P] [--hermes-home DIR]
                           Ensure an orchestrator for EVERY registry project
                           plus the `general` catch-all (idempotent, bulk)
  orch-sync [--dry-run] [--only A,B] [--skills-source DIR] [--json]
            [--hermes-home DIR]
                           Bring every live <project>-orch profile in line with
                           the template: re-render SOUL base + Operational /
                           work rules (project Role section kept), add missing
                           standard orchestrator skills. Never touches config,
                           memory, sessions or project skills.
                           --skills-source is where the shared skill pack is
                           READ from; it defaults to <hermes-home>/skills, so
                           --hermes-home DIR moves it to DIR/skills (an
                           explicit --skills-source always wins).
  project-skill <project> --to A[,B…] [--from DIR] [--dry-run] [--force]
            [--json] [--hermes-home DIR]
                           Fan the canonical <project>-project skill from the
                           <project>-orch profile's skills tree (override the
                           read tree with --from DIR) into the named worker
                           profiles. Collision-guarded (a name that already
                           resolves from another path is never duplicated),
                           no-churn (an existing resolving copy is left
                           alone unless --force, which backs it up under
                           <profile>/skills-backups/ — never deletes).
                           Refuses with exit 2 when the canonical is absent
                           (nothing written); a per-target failure exits 1.
                           Supply hook for the "Unknown skill(s)" worker-death
                           class: card refusals name this verb.
  reasoning-sync [--dry-run] [--json] [--hermes-home DIR]
                           Set agent/delegation reasoning_effort in every live
                           profile from the applied template's reasoning policy
                           (tiers: max / standard / light). Run by
                           `hscc template apply`; only those two keys change.
                           The policy itself is read from
                           $HSCC_REASONING_POLICY (~/.hscc/state/… by
                           default): cluster-global config, NOT under the
                           hermes home, so --hermes-home does not move it.
  provision-check         Report each profile's EFFECTIVE memory provider /
                           char limit / compaction cap / summarization endpoint
                           (provisioning verifier, read-only)
"""
import json
import os
import subprocess
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rolelib
import generator
import author
import autonomy
import orchestrators
import orch_sync
import project_skill
import reasoning_sync
import role_soul_check
import migrate_main
import _theme
from _theme import escape, make_console, panel, status_panel, table


def _base_identity():
    with open(rolelib.BASE_IDENTITY_PATH) as f:
        return f.read()


def _usage(msg: str):
    """Print a usage/error line to stderr via the themed console (plain on a
    pipe). Human-facing only — never used on a machine (--json) path."""
    make_console(file=sys.stderr).print(f"[error]{escape(msg)}[/error]")


# ── --hermes-home: the supported way to point a write at another home ────────
#
# Until now the only lever a harness had was the environment, and the
# environment lies: hermes' resolver returns the LIVE root for any HERMES_HOME
# that resolves *under* ``~/.hermes`` (hermes_constants._hermes_root_of), so a
# throwaway home placed in a Hermes scratch dir — which is where every Hermes
# scratch dir lives — wrote the operator's ``~/.hermes/profiles`` and exited 0
# (t_10ccaf80). The flag is an explicit INTENT: it applies the home, then proves
# the writers actually resolve to it before touching anything. A bootstrap that
# passes no flag runs none of this and still targets the real home.
#
# Exit code 2 means "refused before any write" — distinct from 1 (a per-item
# failure after writes began), so a caller can tell "nothing happened" from
# "something partially happened".
HOME_FLAG = "--hermes-home"
EXIT_WRONG_TARGET = 2


def _pop_option(rest, name):
    """Remove ``--name VALUE`` from *rest* in place. Returns (value, missing_value)."""
    if name not in rest:
        return None, False
    i = rest.index(name)
    if i + 1 >= len(rest):
        return None, True
    value = rest[i + 1]
    del rest[i:i + 2]
    return value, False


def _pin_profile_root(raw_home, cmd):
    """Apply ``--hermes-home`` and verify the writers honour it, before any write.

    Returns the profiles dir this run will write. Raises
    :class:`rolelib.ProfileRootMismatch` when the requested home is not what the
    writer resolves — the caller must stop with nothing written.
    """
    requested = os.path.realpath(os.path.expanduser(raw_home))
    rolelib.apply_hermes_home(requested)
    expected = os.path.join(requested, "profiles")
    rolelib.assert_profile_root(expected, purpose=f"{cmd} {HOME_FLAG}")
    return expected


def _take_home_flag(argv, cmd):
    """Parse + honour ``--hermes-home`` for a profile-writing command.

    Returns ``(profiles_dir, rest, error_code)``. ``profiles_dir`` is None when
    no home was requested (the shipped bootstrap path — nothing is applied and
    nothing is asserted). On a divergence it reports the mismatch to stderr and
    returns ``EXIT_WRONG_TARGET`` so stdout stays free of a partial report.
    """
    rest = list(argv)
    home, missing = _pop_option(rest, HOME_FLAG)
    if missing:
        _usage(f"Usage: hscc.py {cmd} [{HOME_FLAG} DIR]")
        return None, rest, 1
    if not home:
        return None, rest, None
    try:
        target = _pin_profile_root(home, cmd)
    except rolelib.ProfileRootMismatch as e:
        _usage(str(e))
        return None, rest, EXIT_WRONG_TARGET
    # stderr: stdout on these commands is machine-captured JSON.
    make_console(file=sys.stderr).print(
        f"[dim]profile-root intent honoured: writing {escape(target)}[/dim]")
    return target, rest, None


def cmd_generate(argv=()):
    """Refresh every role profile. ``--hermes-home DIR``: see HOME_FLAG."""
    _target, rest, err = _take_home_flag(argv, "generate")
    if err is not None:
        return err
    if rest:
        _usage(f"Usage: hscc.py generate [{HOME_FLAG} DIR]")
        return 1
    base = _base_identity()
    out = []
    failures = []
    for spec_file in rolelib.list_spec_files():
        try:
            spec = rolelib.load_spec(spec_file)
            changed = generator.generate_profile(spec, base)
            out.append({"role": spec["name"], "changed": changed})
        except Exception as e:
            failures.append({"file": os.path.basename(spec_file), "error": str(e)})
    result = {"generated": out}
    if failures:
        result["failures"] = failures
    # The legacy cluster-wide role is retired by compose_soul above. The
    # data-preserving half (copy the old catch-all's memory/sessions, mark the
    # catch-all retired) needs the main profile to exist; on a fresh install
    # generate runs first, so it reports "missing" and orch-all finishes the
    # migration after creating the main profile.
    migration = migrate_main.migrate(rolelib.PROFILES_DIR)
    if migration.get("changed"):
        result["migration"] = migration
    # --json byte-identity: the machine payload stays RAW print(json.dumps),
    # never routed through a Console (no ANSI / no reformat) — bootstrap and
    # scripts capture + json.load() this.
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if failures else 0


def cmd_create(argv):
    if len(argv) < 2:
        _usage("Usage: hscc-roles create <name> <description...>")
        return 1
    name = argv[0]
    desc = " ".join(argv[1:])
    path = author.create_role(name, desc)
    # The spec is only half the artefact: until git has it, the profile it mints
    # is one plugin re-sync away from being orphaned (t_00d9581d — the ops block in
    # generator.py routes operators to mint from the DEPLOYED plugin copy, which is
    # not a repo, and then to file a card to commit the spec). So say what keeps it.
    prov = rolelib.spec_provenance(path)
    lines = [f"[ok]created[/ok] role [accent]{escape(name)}[/accent]",
             f"[label]spec:[/label] {escape(path)}",
             _create_provenance_line(prov)]
    if prov["commands"]:
        lines.extend(f"  {escape(c)}" for c in prov["commands"])
    lines.append("[dim]next: run `hscc-roles generate` to build the profile[/dim]")
    make_console().print(panel("hscc-roles create", "\n".join(lines)))
    return 0


def _create_provenance_line(prov):
    """One honest line on whether the minted spec survives the next re-sync.

    Never an all-clear on a tree git could not be asked about: ``unknown`` and
    ``outside-repo`` both name the loss they lead to, because the failure this
    guards was silent (``marketing``'s spec existed, untracked, for ~6 hours).
    """
    state = prov["state"]
    if state == "tracked":
        return (f"[ok]tracked by git[/ok] ({escape(prov['detail'])}) — this spec "
                "survives a plugin re-sync.")
    if state == "untracked":
        return (f"[warn]NOT tracked by git[/warn] — {escape(prov['detail'])}. Until "
                "it is committed, no other host gets this role and the next "
                "checkout/re-sync can drop it while the profile survives (the "
                "`marketing` loss). Commit it:")
    if state == "unknown":
        return (f"[warn]git could not confirm this spec is tracked[/warn] — "
                f"{escape(prov['detail'])}. Treat it as untracked and commit it:")
    return (f"[error]minted OUTSIDE the tracked hscc repo[/error] — "
            f"{escape(prov['detail'])}. The next re-sync of this deployed plugin dir "
            "from the repo restores the tracked specs and deletes this file, while "
            "the profile built from it survives (exactly how `marketing` lost its "
            "spec, t_f2630ca3). Copy it into `hscc-roles/roles/` in the tracked hscc "
            "checkout and commit it there — that is the follow-up card the fleet ops "
            "block asks for; without it this role is temporary.")


def cmd_list():
    rows = []
    for spec_file in rolelib.list_spec_files():
        spec = rolelib.load_spec(spec_file)
        pdir = os.path.join(rolelib.PROFILES_DIR, spec["name"])
        rows.append({"role": spec["name"],
                     "profile_exists": os.path.isdir(pdir)})
    tb = table("hscc-roles — role specs")
    tb.add_column("role", style="accent")
    tb.add_column("profile")
    for r in rows:
        tb.add_row(escape(r["role"]), "yes" if r["profile_exists"] else "no")
    make_console().print(tb)
    return _report_spec_coverage()


def _report_spec_coverage():
    """Print the spec-coverage census; 1 when a live worker profile has no spec.

    The table above is spec-driven, so the fault this reports is invisible in it:
    a profile under ``PROFILES_DIR`` whose spec is gone. The pytest guard
    ``test_every_hscc_owned_worker_profile_has_role_spec`` catches that inside the
    repo; on a deployed host nothing did, and the guard also cannot see a spec that
    is present but untracked. Both come from
    :func:`role_soul_check.spec_coverage` (orphan) and ``git ls-files``
    (provenance) — one census, ``ls roles/``, no second spec location.

    Exit codes are deliberately split: an orphan is the guard's own condition, so
    it fails the command; an untracked spec is a WARNING, because the fleet's ops
    block mints specs on purpose ahead of the commit card — failing there would
    make the documented workflow look broken and get routed around.
    """
    census = role_soul_check.spec_coverage()
    if census["vacuous"]:
        # Vacuous, not healthy: the reason and the zero are both printed.
        make_console().print(panel(
            "spec coverage",
            f"[dim]VACUOUS — {escape(census['detail'])} — nothing audited, so this "
            "is NOT an all-clear.[/dim]"))
        return 0
    lines = []
    for name in census["orphans"]:
        lines.append(f"[error]orphan[/error] {escape(name)}: worker-signature "
                     f"profile with no roles/{escape(name)}.yaml — `generate` skips "
                     "it, so nothing can repair its SOUL. Author the spec "
                     f"(`hscc.py create {escape(name)} \"…\"`), or remove the "
                     "profile if the role was retired.")
    if not census["git_known"]:
        lines.append(
            f"[warn]provenance unknown[/warn] {escape(rolelib.ROLES_DIR)} is not the "
            "tracked hscc repo's own `hscc-roles/roles`, so NO spec here is "
            "protected by git — minted specs are dropped by the next plugin "
            "re-sync. Run `list` from the repo checkout to check provenance.")
    for name in census["untracked"]:
        lines.append(f"[warn]untracked[/warn] roles/{escape(name)}.yaml is on disk "
                     "but absent from `git ls-files` — the next re-sync deletes it "
                     "and orphans the profile built from it (the `marketing` loss). "
                     "Commit it.")
    if not lines:
        top, _rel = rolelib.roles_repo()
        lines.append(f"[ok]coverage ok[/ok] {census['worker_scanned']} "
                     f"worker-signature profile(s) all have a spec, and every spec "
                     f"in roles/ is tracked by git"
                     + (f" ({escape(top)})" if top else ""))
    make_console().print(panel("spec coverage", "\n".join(lines)))
    return 1 if census["orphans"] else 0


def cmd_validate():
    errs = []
    for spec_file in rolelib.list_spec_files():
        try:
            rolelib.load_spec(spec_file)
        except ValueError as e:
            errs.append(str(e))
    if errs:
        make_console().print(status_panel(
            "\n".join(escape(e) for e in errs), "error", title="validate"))
    else:
        make_console().print(status_panel(
            "all role specs valid", "ok", title="validate"))
    return 1 if errs else 0


def cmd_autonomy(argv):
    if argv:
        autonomy.set_state(argv[0])
    state = "on" if autonomy.is_on() else "off"
    make_console().print(panel(
        "autonomy",
        f"fleet autonomy is [accent]{state}[/accent]",
    ))
    return 0


def cmd_orch(argv):
    """Ensure + report a project's orchestrator profile (single project).

    Usage: hscc.py orch <project|general> [--registry PATH] [--hermes-home DIR]
    Idempotent — re-running never clobbers an existing profile's memory/sessions.
    """
    rest = list(argv)
    _target, rest, err = _take_home_flag(rest, "orch")
    if err is not None:
        return err
    registry, missing = _pop_option(rest, "--registry")
    if missing:
        _usage(f"Usage: hscc.py orch <project|general> [--registry PATH] [{HOME_FLAG} DIR]")
        return 1
    if len(rest) != 1:
        _usage(f"Usage: hscc.py orch <project|general> [--registry PATH] [{HOME_FLAG} DIR]")
        return 1
    project = rest[0] or None
    base = _base_identity()
    try:
        result = orchestrators.ensure_orchestrator(project, base_identity=base,
                                                    path=registry)
        # --json byte-identity: raw print(json.dumps), never themed.
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except orchestrators.OrchestratorError as e:
        make_console().print(status_panel(
            escape(str(e)), "error", title="orch"))
        return 1


def cmd_orch_all(argv):
    """Ensure an orchestrator for EVERY registry project + the `general` catch-all.

    Usage: hscc.py orch-all [--registry PATH] [--hermes-home DIR]

    Idempotent — re-running never clobbers an existing profile's memory/sessions
    (``ensure_orchestrator`` guarantees this). One invocation covers the whole
    registry so bootstrap can provision the full per-project orchestrator fleet
    without enumerating projects itself.

    stdout is PURE JSON (callers may capture + ``json.load()`` it): per-profile
    results (profile/session/board/changed) plus any failures. On an existing
    install it also migrates to the main orchestrator: the legacy identities'
    memories/sessions are copied (missing files only, never moved or
    overwritten), both legacy SOULs are marked retired, and a ``migration``
    block is added only when that run actually changed something. Warnings for
    a missing/unreadable registry go to stderr, not stdout. A failure on one
    project never aborts the rest — every project is attempted, failures are
    collected, and the exit code is non-zero iff at least one failed.
    """
    rest = list(argv)
    _target, rest, err = _take_home_flag(rest, "orch-all")
    if err is not None:
        return err
    registry, missing = _pop_option(rest, "--registry")
    if missing:
        _usage(f"Usage: hscc.py orch-all [--registry PATH] [{HOME_FLAG} DIR]")
        return 1

    base = _base_identity()

    # Which projects to provision: every registry project plus `general`.
    # A missing/unreadable registry yields an empty list — we still ensure
    # `general` (the project-less default must work on a bare machine) and
    # warn rather than dying. Warnings go to stderr via the themed console
    # (plain on a pipe), never stdout — stdout stays pure JSON.
    try:
        projects = orchestrators.list_registry_projects(registry)
    except Exception as e:  # defensive: never abort the whole command on registry
        projects = []
        make_console(file=sys.stderr).print(
            f"[warn]{escape(f'warn: registry unreadable; ensuring only `general`: {e}')}[/warn]")
    if not projects:
        make_console(file=sys.stderr).print(
            "[warn]warn: no registry projects found; ensuring only `general`[/warn]")

    targets = projects + ["general"]
    ensured = []
    failures = []
    for project in targets:
        try:
            result = orchestrators.ensure_orchestrator(
                project, base_identity=base, path=registry)
            ensured.append({
                "project": result["project"],
                "profile": result["profile"],
                "session": result["session"],
                "board": result["board"],
                "changed": result["changed"],
                **({"orchpad": result["orchpad"]}
                   if result.get("orchpad") is not None else {}),
            })
        except orchestrators.OrchestratorError as e:
            failures.append({"project": project, "error": str(e)})
        except Exception as e:  # non-orchestrator errors also isolated per project
            failures.append({"project": project, "error": f"{type(e).__name__}: {e}"})

    report = {"requested": targets, "ensured": ensured}
    if failures:
        report["failures"] = failures
    # Upgrade path: the main profile now exists (or existed), so carry the
    # legacy catch-all's memory/sessions over and retire both old identities.
    # A fresh install and every re-run report changed=False, leaving the JSON
    # contract unchanged.
    migration = migrate_main.migrate(rolelib.PROFILES_DIR)
    if migration.get("changed"):
        report["migration"] = migration
    # --json byte-identity: raw print(json.dumps), never themed.
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if failures else 0


class EffectiveConfigError(Exception):
    """A profile's effective config could not be resolved via Hermes' loader."""


# The four provisioning fields provision-check reports. Each names a dotted
# path into the config dict (as produced by Hermes' load_config / the profile's
# raw config.yaml) and a stable report key.
_FIELD_DEFS = [
    ("memory_provider", ("memory", "provider")),
    ("memory_char_limit", ("memory", "memory_char_limit")),
    ("threshold_tokens", ("compression", "threshold_tokens")),
    ("summarization_base_url", ("auxiliary", "compression", "base_url")),
]

# Human label for each report key (dotted config path), for the table view.
_FIELD_LABELS = {
    "memory_provider": "memory.provider",
    "memory_char_limit": "memory.memory_char_limit",
    "threshold_tokens": "compression.threshold_tokens",
    "summarization_base_url": "auxiliary.compression.base_url",
}

_EFFECTIVE_LOADER = r'''
import json
import os
import sys

# The profile whose EFFECTIVE config we resolve. HERMES_HOME is set to the
# profile dir so Hermes' own get_config_path() targets <profile-dir>/config.yaml
# — a profile's config does NOT inherit the flat ~/.hermes/config.yaml.
home = sys.argv[1]
os.environ["HERMES_HOME"] = home

# hermes_cli lives under ~/.hermes/hermes-agent (never on a normal sys.path).
# Add it exactly the way hscc_daemon/autodown.py does, honouring
# HERMES_AGENT_PATH. Run in a FRESH subprocess, so a failure here can never
# poison the parent's in-process config cache or env.
hermes_path = os.path.expanduser(os.environ.get("HERMES_AGENT_PATH", "~/.hermes/hermes-agent"))
if hermes_path not in sys.path:
    sys.path.insert(0, hermes_path)

from hermes_cli.config import load_config  # noqa: E402

cfg = load_config() or {}
mem = cfg.get("memory") if isinstance(cfg.get("memory"), dict) else {}
comp = cfg.get("compression") if isinstance(cfg.get("compression"), dict) else {}
aux = cfg.get("auxiliary") if isinstance(cfg.get("auxiliary"), dict) else {}
ccomp = aux.get("compression") if isinstance(aux.get("compression"), dict) else {}

print(json.dumps({
    "memory_provider": mem.get("provider"),
    "memory_char_limit": mem.get("memory_char_limit"),
    "threshold_tokens": comp.get("threshold_tokens"),
    "summarization_base_url": ccomp.get("base_url"),
}, ensure_ascii=False))
'''


def _provision_profile_names(registry=None):
    """The profile names provision-check iterates — exactly the set orch-all
    provisions: an orchestrator profile per registry project (``<P>-orch``)
    plus the main orchestrator (the name stored by bootstrap, default
    ``general``). Degrades to just the main profile on a missing/unreadable
    registry, mirroring orch-all."""
    projects = orchestrators.list_registry_projects(registry)
    return [f"{p}-orch" for p in projects] + [orchestrators.main_profile()]


def _nested_get(data, keys):
    cur = data
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def _read_profile_raw(profile_dir):
    """Read a profile's raw config.yaml as a dict (the on-disk side of the
    comparison). None when the file is absent; the parsed mapping otherwise.
    This is a plain read of what's ON DISK — effective resolution is
    _load_effective_config's job, never here."""
    cfg_path = os.path.join(profile_dir, "config.yaml")
    if not os.path.isfile(cfg_path):
        return None
    with open(cfg_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def _load_effective_config(profile_dir):
    """Resolve a profile's EFFECTIVE config by invoking Hermes' own
    ``load_config()`` with ``HERMES_HOME=<profile_dir>``, in an isolated
    subprocess so no in-process env/cache state leaks between profiles and a
    crash can never poison the parent. Returns a dict of the four effective
    values. Raises :class:`EffectiveConfigError` on any failure so the caller
    reports the profile explicitly rather than skipping it."""
    try:
        res = subprocess.run(
            [sys.executable, "-c", _EFFECTIVE_LOADER, profile_dir],
            capture_output=True, text=True, timeout=60,
        )
    except subprocess.SubprocessError as e:
        raise EffectiveConfigError(f"could not run Hermes loader: {e}") from e
    # Hermes may print warnings to stdout before the JSON; take the LAST
    # non-empty line as the payload.
    payload = ""
    for line in reversed(res.stdout.splitlines()):
        if line.strip():
            payload = line
            break
    if res.returncode != 0 or not payload:
        err = (res.stderr or "").strip()
        raise EffectiveConfigError(
            f"Hermes loader failed: {err or res.stdout.strip() or 'empty output'}")
    try:
        return json.loads(payload)
    except ValueError as e:
        raise EffectiveConfigError(
            f"loader returned unparseable output: {payload!r}") from e


def _profile_report(name, profile_dir):
    """Build the provision-check report for one profile.

    Reports BOTH the on-disk raw value and the EFFECTIVE value for each field,
    flagging a per-field discrepancy when a raw value the operator set on disk
    did NOT take effect (effective differs) — the silently-defaulted case
    (e.g. the memory block falling back to the 2200-char default). A field with
    no raw value simply runs whatever effective resolves to; that is not a
    discrepancy, it is a not-pinned field the report still surfaces."""
    raw = _read_profile_raw(profile_dir)
    effective = _load_effective_config(profile_dir)
    fields = {}
    for key, path in _FIELD_DEFS:
        raw_value = _nested_get(raw, path) if raw is not None else None
        eff_value = effective.get(key)
        fields[key] = {
            "raw": raw_value,
            "effective": eff_value,
            "discrepancy": raw_value is not None and raw_value != eff_value,
        }
    any_disc = any(f["discrepancy"] for f in fields.values())
    return {
        "profile": name,
        "config": os.path.join(profile_dir, "config.yaml") if raw is not None else None,
        "fields": fields,
        "discrepancy": any_disc,
    }


def cmd_provision_check(argv):
    """Report each profile's EFFECTIVE memory/compaction provisioning.

    Usage: hscc.py provision-check [--registry PATH] [--profile NAME] [--json]

    For every profile in the provisioning set (a ``<P>-orch`` per registry
    project plus the main orchestrator (the bootstrap-stored name, default
    ``general``) — the same set orch-all
    provisions) this resolves <profile>/config.yaml and reports the values
    Hermes would ACTUALLY use: memory.provider, memory.memory_char_limit,
    compression.threshold_tokens (compaction cap) and the aggregate
    auxiliary.compression base_url (the summarization endpoint), by invoking
    Hermes' own load_config() with HERMES_HOME set to the profile dir. It never
    reimplements a parser and never trusts the flat config — a profile's config
    does not inherit it, so a value can read correct on disk while the profile
    silently runs the default. Each field reports BOTH its on-disk raw value
    and the effective value, flagging a discrepancy when the two differ. A
    profile that cannot be resolved is reported explicitly, not skipped.

    --json keeps stdout PURE JSON (raw print(json.dumps), never themed).
    """
    as_json = "--json" in argv
    rest = [a for a in argv if a != "--json"]
    registry = None
    profile_filter = None
    usage = "Usage: hscc.py provision-check [--registry PATH] [--profile NAME] [--json]"
    if "--registry" in rest:
        i = rest.index("--registry")
        if i + 1 >= len(rest):
            _usage(usage)
            return 1
        registry = rest[i + 1]
        del rest[i:i + 2]
    if "--profile" in rest:
        i = rest.index("--profile")
        if i + 1 >= len(rest):
            _usage(usage)
            return 1
        profile_filter = rest[i + 1]
        del rest[i:i + 2]
    if rest:
        _usage(usage)
        return 1
    if not os.path.isdir(rolelib.PROFILES_DIR):
        report = {"error": f"no profiles dir at {rolelib.PROFILES_DIR}"}
        if as_json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            make_console().print(status_panel(
                escape(report["error"]), "error", title="provision-check"))
        return 1

    profiles = []
    for name in _provision_profile_names(registry):
        if profile_filter and name != profile_filter:
            continue
        profile_dir = os.path.join(rolelib.PROFILES_DIR, name)
        if not os.path.isdir(profile_dir):
            profiles.append({
                "profile": name,
                "config": None,
                "error": "missing profile dir",
            })
            continue
        try:
            profiles.append(_profile_report(name, profile_dir))
        except EffectiveConfigError as e:
            profiles.append({
                "profile": name,
                "config": os.path.join(profile_dir, "config.yaml"),
                "error": str(e),
            })

    if as_json:
        # --json byte-identity: raw print(json.dumps), never themed.
        print(json.dumps(profiles, indent=2, ensure_ascii=False))
        return 1 if any(p.get("error") or p.get("discrepancy") for p in profiles) else 0

    for p in profiles:
        if p.get("error"):
            make_console().print(status_panel(
                escape(f"{p['profile']}: {p['error']}"),
                "error", title="provision-check"))
            continue
        tb = table(f"provision-check — {escape(p['profile'])}")
        tb.add_column("field", style="label")
        tb.add_column("raw (on-disk)")
        tb.add_column("effective (Hermes)")
        tb.add_column("note")
        for key, _path in _FIELD_DEFS:
            f = p["fields"][key]
            note = "DISCREPANCY" if f["discrepancy"] else ""
            tb.add_row(
                escape(_FIELD_LABELS[key]),
                escape(_fmt_raw(f["raw"])),
                escape(_fmt_raw(f["effective"])),
                note,
            )
        make_console().print(tb)
    return 1 if any(p.get("error") or p.get("discrepancy") for p in profiles) else 0


def cmd_orch_sync(argv):
    """`orch-sync`: see orch_sync.py. --dry-run reports without writing.

    Usage: hscc.py orch-sync [--dry-run] [--only A,B] [--skills-source DIR]
                             [--json] [--hermes-home DIR]

    ``--hermes-home DIR`` (see HOME_FLAG) names the home whose ``profiles/`` this
    syncs: an assertion, refused with exit 2 and nothing written when hermes'
    resolver disagrees.

    ``--skills-source DIR`` is where the shared orchestrator skill pack is READ
    from. It defaults to ``<hermes-home>/skills`` — so a plain run reads the
    operator's own ``~/.hermes/skills``, and ``--hermes-home DIR`` moves the
    default to ``DIR/skills`` instead of quietly reading the operator's skill
    tree into a sandbox. An explicit ``--skills-source`` always wins.
    """
    rest = list(argv)
    # BEFORE the option loop: the --skills-source default below is derived from
    # rolelib.HERMES_HOME, which apply_hermes_home re-derives. Parsing the flag
    # afterwards would let a sandboxed sync read the operator's skill tree.
    _target, rest, err = _take_home_flag(rest, "orch-sync")
    if err is not None:
        return err
    opts = {"dry": False, "only": None, "json": False, "source": None}
    usage = ("Usage: hscc.py orch-sync [--dry-run] [--only A,B] "
             f"[--skills-source DIR] [--json] [{HOME_FLAG} DIR]")
    while rest:
        a = rest.pop(0)
        if a == "--dry-run":
            opts["dry"] = True
        elif a == "--json":
            opts["json"] = True
        elif a in ("--only", "--skills-source") and rest:
            v = rest.pop(0)
            if a == "--only":
                opts["only"] = [x for x in v.split(",") if x]
            else:
                opts["source"] = os.path.expanduser(v)
        else:
            _usage(usage)
            return 1
    if opts["source"] is None:
        # The read root follows the write root (documented above) rather than
        # always resolving to the operator's home.
        opts["source"] = os.path.join(rolelib.HERMES_HOME, "skills")
    reports = orch_sync.sync_all(rolelib.PROFILES_DIR, _base_identity(), opts["source"],
                                 only=opts["only"], dry_run=opts["dry"])
    if opts["json"]:
        print(json.dumps({"dry_run": opts["dry"], "profiles": reports}, indent=2))
        return 0
    tb = table("hscc-roles orch-sync" + (" (dry run)" if opts["dry"] else ""))
    for col in ("profile", "SOUL", "playbook", "skills added", "no shared copy"):
        tb.add_column(col)
    for r in reports:
        tb.add_row(escape(r["profile"]), escape(r["soul"]),
                   escape(r["playbook"]),
                   escape(", ".join(r["skills_added"]) or "-"),
                   escape(", ".join(r["skills_missing_source"]) or "-"))
    make_console().print(tb)
    return 0


def cmd_project_skill(argv):
    """`project-skill`: see project_skill.py. --dry-run reports without writing.

    Usage: hscc.py project-skill <project> --to A[,B] [--from DIR]
                                [--dry-run] [--force] [--json]
                                [--hermes-home DIR]

    Writes the target profiles' ``skills/`` trees, so like every writing
    command it takes ``--hermes-home DIR`` (see HOME_FLAG): an assertion,
    refused with exit 2 and nothing written when hermes' resolver disagrees.
    The canonical read tree defaults to
    ``<profiles-dir>/<project>-orch/skills``; ``--from DIR`` always wins.
    """
    rest = list(argv)
    _target, rest, err = _take_home_flag(rest, "project-skill")
    if err is not None:
        return err
    usage = ("Usage: hscc.py project-skill <project> --to A[,B] "
             f"[--from DIR] [--dry-run] [--force] [--json] [{HOME_FLAG} DIR]")
    to, from_dir = None, None
    dry, force, as_json = False, False, False
    positional = []
    while rest:
        a = rest.pop(0)
        if a == "--dry-run":
            dry = True
        elif a == "--force":
            force = True
        elif a == "--json":
            as_json = True
        elif a in ("--to", "--from") and rest:
            v = rest.pop(0)
            if a == "--to":
                to = [x.strip() for x in v.split(",") if x.strip()]
            else:
                from_dir = v
        elif a.startswith("-"):
            _usage(usage)
            return 1
        else:
            positional.append(a)
    if len(positional) != 1 or not to:
        _usage(usage)
        return 1
    report = project_skill.fan_project_skill(
        positional[0], rolelib.PROFILES_DIR, to,
        source_root=from_dir, dry_run=dry, force=force)
    if report["refused"]:
        if as_json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return report["refused"]["code"]
        _usage(f"project-skill: {report['refused']['reason']}")
        return report["refused"]["code"]
    if as_json:
        # --json byte-identity: raw print(json.dumps), never themed.
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        tb = table("hscc-roles project-skill "
                   + escape(report["skill"])
                   + (" (dry run)" if dry else ""))
        for col in ("profile", "action", "backup", "note"):
            tb.add_column(col)
        for t in report["targets"]:
            tb.add_row(escape(t["profile"]), escape(t["action"]),
                       escape(t["backup"] or "-"), escape(t["reason"]))
        make_console().print(tb)
    return (project_skill.EXIT_TARGET_FAILED
            if any(t["action"] == "error" for t in report["targets"]) else 0)


def cmd_reasoning_sync(argv):
    """`reasoning-sync`: see reasoning_sync.py.

    Usage: hscc.py reasoning-sync [--dry-run] [--json] [--hermes-home DIR]

    ``--hermes-home DIR`` (see HOME_FLAG) names the home whose ``profiles/`` get
    the reasoning keys: an assertion, refused with exit 2 and empty stdout when
    hermes' resolver disagrees — stdout on this command is machine-captured
    JSON, so a refusal must not print a partial report.

    The POLICY it applies is read from ``$HSCC_REASONING_POLICY``
    (``~/.hscc/state/reasoning_policy.json`` by default) — cluster-global config
    that lives outside the hermes home, so ``--hermes-home`` does NOT move it.
    """
    rest = list(argv)
    _target, rest, err = _take_home_flag(rest, "reasoning-sync")
    if err is not None:
        return err
    dry = "--dry-run" in rest
    as_json = "--json" in rest
    unknown = [a for a in rest if a not in ("--dry-run", "--json")]
    if unknown:
        _usage(f"Usage: hscc.py reasoning-sync [--dry-run] [--json] [{HOME_FLAG} DIR]")
        return 1
    policy = generator.load_reasoning_policy()
    reports = reasoning_sync.sync_all(rolelib.PROFILES_DIR, policy, dry_run=dry)
    if as_json:
        print(json.dumps({"dry_run": dry, "policy": policy, "profiles": reports}, indent=2))
        return 0
    if not policy:
        make_console().print(status_panel(
            "no reasoning policy recorded (apply a template with a `reasoning:` block)",
            "warn", title="reasoning-sync"))
        return 0
    tb = table("hscc-roles reasoning-sync" + (" (dry run)" if dry else "")
               + "  " + " · ".join(f"{t}={v}" for t, v in policy.items()))
    for col in ("profile", "tier", "changed"):
        tb.add_column(col)
    for r in reports:
        tb.add_row(escape(r["profile"]), r["tier"],
                   escape(", ".join(r["changed"]) or (r["status"] if r["status"] != "ok" else "-")))
    make_console().print(tb)
    return 0


def _fmt_raw(v):
    """Render a raw/effective value for the human table: None -> '(unset)'."""
    if v is None:
        return "(unset)"
    return str(v)


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        make_console().print(panel("hscc-roles — usage", str(__doc__)))
        return 0
    cmd = sys.argv[1]
    if cmd == "generate":
        return cmd_generate(sys.argv[2:])
    if cmd == "create":
        return cmd_create(sys.argv[2:])
    if cmd == "list":
        return cmd_list()
    if cmd == "validate":
        return cmd_validate()
    if cmd == "autonomy":
        return cmd_autonomy(sys.argv[2:])
    if cmd == "orch":
        return cmd_orch(sys.argv[2:])
    if cmd == "orch-all":
        return cmd_orch_all(sys.argv[2:])
    if cmd == "provision-check":
        return cmd_provision_check(sys.argv[2:])
    if cmd == "orch-sync":
        return cmd_orch_sync(sys.argv[2:])
    if cmd == "project-skill":
        return cmd_project_skill(sys.argv[2:])
    if cmd == "reasoning-sync":
        return cmd_reasoning_sync(sys.argv[2:])
    make_console(file=sys.stderr).print(
        f"[error]Unknown command: {escape(cmd)}[/error]")
    make_console().print(panel("hscc-roles — usage", str(__doc__)))
    return 1


if __name__ == "__main__":
    sys.exit(main())

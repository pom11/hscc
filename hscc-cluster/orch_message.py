"""orch_message — orchestrator-to-orchestrator nudges (queue-only, signed, audited).

An orchestrator profile sometimes needs to tell *another* orchestrator profile
something short ("the template you asked about is applied", "your card is
blocked on mine"). Doing it by hand means typing into another pane, which is
exactly the thing `repl_inject` exists to do safely. This tool is the narrow,
policed version of that: it is a *nudge* channel between orchestrators, not a
general messaging API.

Everything the operator asked for is enforced in code here, not in prose:

1. **Both ends must be orchestrators.** The sender is the *running* profile's
   identity — resolved the way 1.0.2 resolves it for the whole runtime (the
   bound profile context first, then a launcher-pinned `HERMES_PROFILE`, then
   the profile dir in `HERMES_HOME`; see :func:`running_profile`) — a caller
   cannot claim to be someone else. Each end must be either a
   `*-orch` profile *or* the configured main orchestrator — the name
   `hscc-roles/main_orch.py` resolves, i.e. the same source `hscc main status`
   reads, so a renamed main is accepted without an edit here. Worker profiles
   and `default` are refused, so this tool can never be used to inject into a
   worker's pane or the operator's default REPL.
2. **Queue-only — never an interrupt.** Delivery always goes through
   `repl_inject.inject(..., mode="auto")`, which resolves to `/queue` while the
   target is busy and a plain send when it is idle. `steer` (and the legacy
   interrupting `plain`-while-busy combination) is never chosen by this tool:
   a nudge must not cut off a running turn. The exactly-one-pane rule is
   inherited from `repl_inject.resolve_pane` — a missing *or* ambiguous pane is
   a refusal, never a guess.
3. **Auto-signed.** The body is always prefixed `[from <sender-orch>] `, plus
   `re: t_xxxx ` when `ref_card` names a kanban task. A receiver can always see
   who is speaking and what it is about.
4. **Loop / rate guards.** At most `max_per_hour` messages per
   `(sender, to)` pair (default 6; `orch_message.max_per_hour` in
   `~/.hscc/cluster.json`, `HSCC_ORCH_MSG_MAX_PER_HOUR` env override). AND the
   reply loop guard: when the *inbound message of the current turn* is itself
   a signed nudge (starts with `[from `), answering it with another
   `orch_message` is refused — a chain of agents replying to each other would
   otherwise loop until one of them runs out of context. The inbound text comes
   from the `user_task` kwarg hermes injects into plugin tool handlers
   (plugins/AGENTS.md context kwargs); where that signal is absent the guard
   cannot fire and is a documented no-op — see :func:`_loop_guard_refusal`.
5. **Audit.** Every call — sent *and* refused — appends one JSON line to
   `~/.hscc/state/orch_messages.jsonl`: `ts`, `from`, `to`, `ref_card`,
   `chars`, `delivered`, `verb`, `reason`, `pane`, `body_preview` (first 200
   chars). The full body is deliberately NOT stored. The audit log is also the
   rate limiter's only state: there is no second counter to fall out of sync.

Fail-closed by design: if the audit line cannot be written, the message is NOT
sent (a rate limit you cannot record is a rate limit you cannot enforce).

Delivery is reached through `_load_repl_inject()` — the sibling `hscc-api`
plugin dir on `sys.path`, the same loader `hscc-cluster/hscc.py` and
`hscc_daemon/kanban_pause.py` use. `repl_inject` owns pane discovery, the
busy read and the mode→verb table; this module re-implements none of it and
never calls tmux itself.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time

# ── Policy constants (one place, all of them named in tests) ────────────────

#: Default per-(sender,to) hourly budget. The operator's number.
DEFAULT_MAX_PER_HOUR = 6

#: Config surface: the plugin's own ~/.hscc/cluster.json, block key + subkey
#: (same shape as node_recovery's opt-out block).
CLUSTER_JSON_BASENAME = "cluster.json"
CONFIG_BLOCK_KEY = "orch_message"
CONFIG_MAX_SUBKEY = "max_per_hour"

#: Env override, checked after the config file.
ENV_MAX_PER_HOUR = "HSCC_ORCH_MSG_MAX_PER_HOUR"

#: Audit log lives under <hscc-dir>/state/, next to reasoning_policy.json.
AUDIT_DIRNAME = "state"
AUDIT_BASENAME = "orch_messages.jsonl"

#: How much of the body the audit line keeps. Never more.
BODY_PREVIEW_CHARS = 200

#: Rate window, seconds.
RATE_WINDOW_SEC = 3600

#: The per-project orchestrator namespace. `default` and every worker profile
#: fail it; the ONE main orchestrator does not carry the suffix (its name is the
#: chosen slug itself), so it is accepted through a different door — see
#: :func:`is_orch_profile`.
ORCH_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*-orch$")

#: Identities the main-orchestrator allowance can never legalize. `default` is
#: the unprofiled session (:func:`running_profile` answers it when no profile is
#: set) and rule 1 promises the operator's own REPL is never injectable — so a
#: config that named it as the main orchestrator must not open it. (It is not a
#: paranoia case: `main_orch.validate_name` accepts any lowercase slug, and
#: `default` is one.)
RESERVED_PROFILES = frozenset({"default"})

#: The plugin dir holding the ONE main-orchestrator identity resolver
#: (`hscc-roles/main_orch.py`) — the same module `hscc main status` reads via
#: `hscc_daemon/main_cli.py::status()`. Declared once so the sibling lookup has
#: one place to move to if the deployed layout ever changes.
ROLES_DIRNAME = "hscc-roles"

#: Kanban task ids, as scripts/changelog_fragments.py names them.
REF_CARD_RE = re.compile(r"^t_[0-9a-f]{6,}$")

#: What every signed nudge starts with — the loop guard's marker.
SIGNED_PREFIX = "[from "

# ── Refusal / outcome reasons (machine-readable; asserted by tests) ─────────

REASON_SENT = "sent"
REASON_BAD_ARGS = "bad_args"
REASON_EMPTY = "empty_message"
REASON_BAD_REF = "bad_ref_card"
REASON_SENDER_NOT_ORCH = "sender_not_orch"
REASON_TARGET_NOT_ORCH = "target_not_orch"
REASON_SELF = "self_message"
REASON_LOOP = "loop_guard"
REASON_RATE = "rate_limited"
REASON_NO_REPL = "repl_inject_missing"
REASON_NO_PANE = "no_pane"
REASON_AMBIGUOUS = "ambiguous_pane"
REASON_AMBIGUOUS_SERVER = "ambiguous_server"
REASON_TRANSPORT = "transport_error"
REASON_AUDIT = "audit_unwritable"

#: repl_inject InjectError.kind -> our reason. An unmapped kind is transport-ish
#: and reported as such rather than silently treated as a pane problem.
_INJECT_KIND_REASON = {
    "no_panes": REASON_NO_PANE,
    "ambiguous": REASON_AMBIGUOUS,
    "ambiguous_server": REASON_AMBIGUOUS_SERVER,
    "tmux": REASON_TRANSPORT,
    "empty": REASON_EMPTY,
}


# ── Schemas (OpenAI function-parameters style, as fleet.py/template_tools) ──

ORCH_MESSAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "to": {
            "type": "string",
            "description": "Target orchestrator profile name — a '*-orch' "
                           "profile or the configured main orchestrator "
                           "(worker profiles and 'default' are refused).",
        },
        "message": {
            "type": "string",
            "description": "Short nudge text. The '[from <sender-orch>] ' "
                           "signature is added for you; do not add it yourself.",
        },
        "ref_card": {
            "type": "string",
            "description": "Optional kanban task id this nudge is about "
                           "(t_xxxxxxxx); rendered as 're: t_xxxxxxxx'.",
        },
    },
    "required": ["to", "message"],
    "additionalProperties": False,
}


# ── Paths / config (env-resolved, never a baked ~/.hscc) ────────────────────

def hscc_dir() -> str:
    """HSCC state dir, env-resolved (same rule as node_recovery.hscc_dir())."""
    return os.environ.get("HSCC_DIR") or os.path.expanduser("~/.hscc")


def audit_path() -> str:
    """The JSONL audit log — also the rate limiter's state (single source)."""
    return os.path.join(hscc_dir(), AUDIT_DIRNAME, AUDIT_BASENAME)


def audit_writable(path: str | None = None) -> bool:
    """True when the audit log can be appended to right now.

    The pre-flight probe behind :data:`REASON_AUDIT`: the audit log is the ONLY
    place the hourly count lives, so if it cannot be written the limit cannot be
    enforced — and an uncountable nudge is exactly what the loop guard exists to
    stop. Delivery therefore refuses before touching a pane rather than sending
    something nobody will ever count.
    """
    target = path or audit_path()
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8"):
            pass
        return True
    except OSError:
        return False


def cluster_json_path() -> str:
    """The plugin's config file (cluster.json, which already carries the
    ``node_recovery`` opt-out block)."""
    return os.path.join(hscc_dir(), CLUSTER_JSON_BASENAME)


def max_per_hour(path: str | None = None) -> int:
    """Hourly per-(sender,to) budget: config file, then env, then default.

    Read the way node_recovery reads its own block: a missing file, a missing
    key, a non-dict block or a non-int value each fall through to the next
    source instead of raising, and the default (6) applies when all of them are
    unusable. An env value must be a positive integer to count; a garbage
    override is ignored rather than fatal (a typo in an env var must not turn
    the nudge channel off, and must not make it unlimited either).
    """
    try:
        with open(path or cluster_json_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        block = (data or {}).get(CONFIG_BLOCK_KEY)
        if isinstance(block, dict):
            value = block.get(CONFIG_MAX_SUBKEY)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                return value
    except (OSError, ValueError):
        pass
    raw = os.environ.get(ENV_MAX_PER_HOUR)
    if raw:
        try:
            value = int(str(raw).strip())
        except ValueError:
            return DEFAULT_MAX_PER_HOUR
        if value >= 1:
            return value
    return DEFAULT_MAX_PER_HOUR


# ── Identity ────────────────────────────────────────────────────────────────

def _resolver_profile_name() -> str | None:
    """The profile hermes itself says this task runs FOR, or None when no runtime answers.

    On 1.0.2 a profile-scoped context — a cron tick fired inside the gateway
    process, a routed turn, any runtime-scope binding — points the runtime at
    the owning profile's home through the context-local
    ``hermes_constants.set_hermes_home_override`` and deliberately mutates NO
    env (the comment on that setter: env is "shared by every thread in the
    process"). ``os.environ`` therefore names the LAUNCH identity, never the
    bound one, and an env-only read answers ``"default"`` for a named
    orchestrator's cron REPL — the exact regression this exists for
    (t_a42d8b7e, measured 2026-12-12 01:2x). The one resolver that sees the
    binding is hermes' own :func:`hermes_cli.profiles.current_profile_name`:
    bound override first, else a launcher-pinned
    ``HERMES_PROFILE_NAME``/``HERMES_PROFILE``, else the process
    ``HERMES_HOME`` — and it reads the env pins ONLY outside a binding, so a
    served profile is never re-labelled with the host's identity. Reach it,
    never re-derive it (same rule as :func:`_load_main_orch`).

    Fail-soft to None like every other hermes reach here: no runtime
    importable (a standalone host, a thin-leg interpreter) or a resolver that
    throws means "no resolver", and the caller's env rule then decides — the
    pre-1.0.2 posture, which is still the honest one wherever no override is
    ever bound.
    """
    try:
        from hermes_cli.profiles import current_profile_name
    except ImportError:
        return None
    try:
        name = current_profile_name()
    except Exception:  # noqa: BLE001 — an unusable resolver is no resolver
        return None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def running_profile() -> str:
    """The RUNNING profile's name — the only identity a sender may claim.

    1.0.2 resolves that identity for the whole runtime through
    :func:`_resolver_profile_name` (context binding → launcher pin → process
    home), so a cron REPL of a named orchestrator signs its own name here and
    not ``"default"``. Only where no hermes runtime answers does the
    launcher-env rule decide: ``HERMES_PROFILE``, else a
    ``<hermes-home>/profiles/<name>`` ``HERMES_HOME``, else ``"default"`` —
    which rule 1 refuses anyway. The sender is NOT an argument: an
    orchestrator cannot sign a nudge as someone else.
    """
    name = _resolver_profile_name()
    if name:
        return name
    name = (os.environ.get("HERMES_PROFILE") or "").strip()
    if name:
        return name
    home = (os.environ.get("HERMES_HOME") or "").strip()
    if home:
        parent, _, leaf = os.path.normpath(home).rpartition(os.sep)
        if os.path.basename(parent) == "profiles" and leaf:
            return leaf
    return "default"


def _load_main_orch():
    """Import the sibling ``hscc-roles/main_orch.py``, or None when unavailable.

    The same sibling-dir approach as :func:`_load_repl_inject` and
    ``hscc_daemon/main_wakeups.py::_load_main_orch``: the deployed plugin tree
    keeps ``hscc-roles`` next to ``hscc-cluster``, so the resolver is *reached*
    rather than re-implemented here. A ``sys.path`` entry added for the attempt
    is removed again when the import fails. ``main_orch`` imports PyYAML at
    module level, so a host without it lands here as an ``ImportError`` — and
    the caller degrades to the ``-orch`` rule instead of inventing a name.
    """
    try:
        import main_orch  # noqa: F401  (already importable)
        return main_orch
    except ImportError:
        pass
    roles_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        ROLES_DIRNAME)
    added = None
    if os.path.isdir(roles_dir) and roles_dir not in sys.path:
        sys.path.insert(0, roles_dir)
        added = 0
    try:
        import main_orch  # noqa: F401
        return main_orch
    except ImportError:
        return None
    finally:
        if added is not None and added < len(sys.path) and sys.path[added] == roles_dir:
            sys.path.pop(added)


def main_orchestrator_profile() -> str | None:
    """The CONFIGURED main orchestrator's profile name, or None when unknowable.

    Read from the one resolver that owns the answer —
    ``main_orch.main_profile()``, which is what `hscc main status` prints — so
    this module never spells the name: a bootstrap-chosen or later-renamed main
    is accepted here the moment its state document says so, and an install that
    never stored one follows the resolver's own default rather than a copy of it
    kept here. Deliberately uncached: the read is one small JSON file, and the
    answer has to track the config the instant it changes.
    """
    main_orch = _load_main_orch()
    if main_orch is None:
        return None
    try:
        name = main_orch.main_profile(hscc_dir())
    except Exception:  # noqa: BLE001 — an unusable resolver is no resolver
        return None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def cluster_tools_allowed(ctx) -> bool:
    """May THIS home register the cluster tools? (R3/D-B gate, card t_e98c6ad4)

    The one question the main-only ruling asks at plugin-load time, answered by
    the resolver that owns it (:func:`main_orch.plugin_tools_allowed`) rather
    than by a comparison invented here. R3 tightened D-B: the tool catalog
    registers ONLY where the home resolves to ``<main>`` — the root/gateway home
    keeps this plugin for its HOOKS (and ``hscc-commands`` for the operator's
    wedge verbs), and every worker/project-orch home loads it for hooks only.

    Fail-open whenever the answer cannot be established — no resolver on the
    path, a ctx that is not a Hermes ``PluginContext``, or a resolver that
    throws. Stripping the surface is the dangerous direction: it silences the
    operator's wedge path and, because the gateway multiplexes per-profile
    sessions from the root home, it can strip the orchestrator itself.
    """
    main_orch = _load_main_orch()
    if main_orch is None:
        return True
    try:
        return bool(main_orch.plugin_tools_allowed(ctx, hscc_dir=hscc_dir()))
    except Exception:  # noqa: BLE001 — an unusable resolver must not strip tools
        return True


def is_orch_profile(name: str) -> bool:
    """True for a profile the nudge channel accepts at either end.

    Two doors. The per-project orchestrator namespace (``*-orch``) is the
    shipped one. The other is the configured main orchestrator: it is the ONE
    cluster-wide authority and its name is the chosen slug itself, with no
    ``-orch`` suffix, so before t_9e3d868f it failed the regex and could not use
    its own core tool — it had to shell out to `hscc orch inject`.

    Worker profiles (``backend-engineer``, ``*-engineer``, …) fail both doors,
    and a reserved identity such as ``default`` is refused even when a config
    names it as the main orchestrator, so neither end of the channel can be a
    worker or the operator's own REPL.
    """
    if not name or name in RESERVED_PROFILES:
        return False
    if ORCH_PROFILE_RE.match(name):
        return True
    main = main_orchestrator_profile()
    return main is not None and name == main


def _orch_rule_hint() -> str:
    """The operator-readable 'who is allowed' clause for a rule-1 refusal.

    Names the configured main when it is known, because a refusal that only
    says "must end in '-orch'" sends an operator whose main orchestrator is
    named something else looking in the wrong place.
    """
    main = main_orchestrator_profile()
    if main and main not in RESERVED_PROFILES:
        return (f"name must end in '-orch' or be the configured main "
                f"orchestrator {main!r}")
    return "name must end in '-orch'"


# ── Body composition ────────────────────────────────────────────────────────

def compose_body(sender: str, message: str, ref_card: str | None = None) -> str:
    """`[from <sender-orch>] [re: <ref_card> ]<message>` — the signed body.

    The signature is always present (rule 3), so a receiver can attribute the
    nudge; the reference is inserted between the signature and the text when
    ``ref_card`` is given.
    """
    body = f"{SIGNED_PREFIX}{sender}] "
    if ref_card:
        body += f"re: {ref_card} "
    return body + message


# ── Audit log ───────────────────────────────────────────────────────────────

def _preview(text: str) -> str:
    return (text or "")[:BODY_PREVIEW_CHARS]


def append_audit(entry: dict, path: str | None = None) -> bool:
    """Append one JSONL audit line. True on success, False on failure.

    Failures are swallowed to a boolean on purpose: the caller decides, and for
    a *send* the decision is fail-closed (no audit line -> no send), because the
    audit log is what the rate limit is computed from.
    """
    target = path or audit_path()
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def sent_messages(path: str | None = None) -> list[dict]:
    """Every audit line that records a DELIVERED message, oldest first.

    Malformed lines are skipped (one corrupt line must not blind the guard).
    """
    target = path or audit_path()
    out = []
    try:
        with open(target, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("delivered") is True:
            out.append(entry)
    return out


def delivered_in_window(sender: str, to: str, now: float | None = None,
                        path: str | None = None) -> int:
    """How many messages already went from ``sender`` to ``to`` in this hour.

    Fail-closed on an unreadable timestamp: a delivered line whose ``ts`` is
    missing or unparseable cannot be placed outside the window, so it counts.
    Under-counting would hand out extra budget, which is the wrong direction for
    a loop guard.
    """
    now = time.time() if now is None else now
    cutoff = now - RATE_WINDOW_SEC
    count = 0
    for entry in sent_messages(path):
        if entry.get("from") != sender or entry.get("to") != to:
            continue
        try:
            ts = float(entry.get("ts"))
        except (TypeError, ValueError):
            count += 1
            continue
        if ts >= cutoff:
            count += 1
    return count


# ── repl_inject loader (sibling hscc-api plugin dir) ────────────────────────

def _load_repl_inject():
    """Import ``repl_inject`` from the sibling hscc-api plugin dir, or None.

    Same sibling-dir approach as ``hscc-cluster/hscc.py::_load_repl_inject`` and
    ``hscc_daemon/kanban_pause.py``: that module owns pane discovery, the
    exactly-one-pane rule and the mode vocabulary, so this plugin never
    re-implements them and never runs tmux itself. A ``sys.path`` entry added
    here is removed again when the import fails, so a missing sibling cannot
    leave the process with a polluted path.
    """
    try:
        import repl_inject  # noqa: F401  (already importable)
        return repl_inject
    except ImportError:
        pass
    api_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hscc-api")
    added = None
    if os.path.isdir(api_dir) and api_dir not in sys.path:
        sys.path.insert(0, api_dir)
        added = 0
    try:
        import repl_inject  # noqa: F401
        return repl_inject
    except ImportError:
        return None
    finally:
        if added is not None and added < len(sys.path) and sys.path[added] == api_dir:
            sys.path.pop(added)


#: The pre-parity name of repl_inject's verb table (v2.14.0 and earlier), used
#: only by :func:`_verb_for_mode` when the loaded module predates ``VERB_PREFIX``.
LEGACY_VERB_TABLE_ATTR = "_PREFIX"


def _verb_for_mode(repl, mode: str):
    """The verb prefix for a resolved ``mode``, read from repl_inject's own table.

    GAP-C-4: this module used to carry its own copy of the mode→verb mapping as
    the fallback when the loaded repl_inject exposed no table — a second source
    of truth that had already gone stale (it omitted ``steer``). It is gone: the
    verb always comes out of the module that owns it, so the two cannot diverge.

    Two table names, both belonging to ``repl_inject``:

    * ``VERB_PREFIX`` — the canonical table (parity release onwards), and
    * ``_PREFIX`` — the pre-parity private table on an *older* deployed
      hscc-api (the shipped 2.14.0 payload still has it, and its receipts carry
      ``mode`` but no ``verb``, which is exactly when this runs in production).

    The table's VALUES are never restated here (a source guard in
    tests/test_orch_message.py forbids a verb-prefix literal in this file), so a
    canonical change to either table lands here for free.

    No behaviour change on any mode this tool can produce: it injects with
    ``mode="auto"`` only, and ``auto`` resolves to ``queue``/``plain`` in both
    the current and the pre-parity module, so those are the only values a
    receipt's ``mode`` can hold — and both answer identically to the deleted
    copy against either table. An unknown mode still answers ``None``. The one
    difference is fidelity on modes the tool never asks for: against a
    pre-parity module ``steer`` and ``interrupt`` used to answer ``None`` (the
    copy did not know them) and now answer what that module says — which is the
    staleness GAP-C-4 files, not a regression.
    """
    for attr in ("VERB_PREFIX", LEGACY_VERB_TABLE_ATTR):
        table = getattr(repl, attr, None)
        if isinstance(table, dict) and table:
            return table.get(mode)
    return None


# ── Guards ──────────────────────────────────────────────────────────────────

def _loop_guard_refusal(user_task) -> bool:
    """True when this turn's inbound message is itself a signed nudge.

    The reply-loop rule: a message that arrived already signed `[from ` must
    not be auto-answered with another `orch_message` in the same turn — the
    receiver replies in prose, or does the work, but does not bounce a nudge
    back into the channel. Two orchestrators each auto-answering the other's
    signed message would otherwise ping-pong until a context window gave out.

    The signal is the `user_task` kwarg hermes injects into plugin tool
    handlers (the current turn's inbound user text). It is per-turn, which is
    exactly the scope the rule needs: the same orchestrator may legitimately
    open a nudge on a later turn. When the kwarg is absent (a caller that does
    not supply it) the guard has no evidence and stays silent — documented, and
    covered by a test so the behaviour cannot change by accident.
    """
    if not isinstance(user_task, str):
        return False
    return user_task.lstrip().startswith(SIGNED_PREFIX)


# ── The tool ────────────────────────────────────────────────────────────────

def orch_message(args, *, user_task=None, session_id=None, task_id=None,
                 **_context) -> dict:
    """Send an orchestrator-to-orchestrator nudge (queue-only, signed, audited).

    ``args``: ``{"to": <orch profile>, "message": <text>, "ref_card": t_xxxx?}``.
    ``user_task`` is the current turn's inbound text (hermes context kwarg) and
    feeds the reply loop guard; ``**_context`` absorbs the rest of the plugin
    context kwargs so a hermes addition can never break the call.
    Returns a machine-readable dict (the plugin wrapper JSON-stringifies it):
    ``ok``, ``sent``, ``reason``, ``detail``, ``from``, ``to``, ``chars``,
    ``body_preview``, and — on a real delivery — ``mode``/``verb``/``pane``/
    ``target``/``busy`` from the repl_inject receipt. ``remaining`` is the
    hourly budget left for this pair after the call (None when unknown).

    Every outcome writes one audit line. A refusal never touches the pane.
    """
    if not isinstance(args, dict):
        args = {}
    to = args.get("to")
    message = args.get("message")
    ref_card = args.get("ref_card")
    sender = running_profile()

    def outcome(ok: bool, reason: str, detail: str, *, sent: bool = False,
                verb=None, mode=None, pane=None, target=None, busy=None,
                remaining=None) -> dict:
        body = (compose_body(sender, message, ref_card)
                if isinstance(message, str) else str(message))
        entry = {
            "ts": round(time.time(), 3),
            "from": sender,
            "to": to,
            "ref_card": ref_card,
            "chars": len(message) if isinstance(message, str) else 0,
            "delivered": bool(sent),
            "verb": verb,
            "reason": reason,
            "pane": pane,
            "body_preview": _preview(body),
        }
        if session_id:
            entry["session_id"] = session_id
        audit_ok = append_audit(entry)
        result = {
            "ok": ok,
            "sent": bool(sent),
            "reason": reason,
            "detail": detail,
            "from": sender,
            "to": to,
            "ref_card": ref_card,
            "chars": entry["chars"],
            "body_preview": entry["body_preview"],
            "audit": audit_ok,
        }
        if sent:
            result.update({"mode": mode, "verb": verb, "pane": pane,
                           "target": target, "busy": busy})
        if remaining is not None:
            result["remaining"] = remaining
        return result

    # 1. Argument shape.
    if not isinstance(to, str) or not to.strip():
        return outcome(False, REASON_BAD_ARGS, "'to' must be a non-empty string.")
    to = to.strip()
    if not isinstance(message, str) or not message.strip():
        return outcome(False, REASON_EMPTY, "'message' must be a non-empty string.")
    if ref_card is not None:
        if not isinstance(ref_card, str) or not REF_CARD_RE.match(ref_card.strip()):
            return outcome(False, REASON_BAD_REF,
                           "'ref_card' must look like a kanban task id (t_ + hex).")
        ref_card = ref_card.strip()

    # 2. Both ends must be orchestrators (rule 1); sender is the running profile.
    #    `*-orch` or the configured main orchestrator — see is_orch_profile().
    if not is_orch_profile(sender):
        return outcome(False, REASON_SENDER_NOT_ORCH,
                       f"sender {sender!r} is not an orchestrator profile "
                       f"({_orch_rule_hint()}); this tool is orch-to-orch only.")
    if not is_orch_profile(to):
        return outcome(False, REASON_TARGET_NOT_ORCH,
                       f"target {to!r} is not an orchestrator profile "
                       f"({_orch_rule_hint()}); workers and 'default' are "
                       f"never injectable through this tool.")
    if to == sender:
        return outcome(False, REASON_SELF,
                       "the sender and the target are the same profile — an "
                       "orchestrator nudging itself is a loop, not a message.")

    # 3. Reply loop guard (rule 4b).
    if _loop_guard_refusal(user_task):
        return outcome(False, REASON_LOOP,
                       "this turn was opened by a signed '[from ...]' nudge, so "
                       "it must not be answered with another orch_message. "
                       "Reply in prose (or do the work) instead — the sender "
                       "sees your pane either way.")

    # 4. Rate limit (rule 4a) — computed from the audit log itself.
    limit = max_per_hour()
    used = delivered_in_window(sender, to)
    if used >= limit:
        return outcome(False, REASON_RATE,
                       f"hourly limit reached for {sender} -> {to} "
                       f"({used}/{limit} in the last {RATE_WINDOW_SEC}s). "
                       f"Raise it with {CONFIG_BLOCK_KEY}.{CONFIG_MAX_SUBKEY} in "
                       f"{cluster_json_path()} or {ENV_MAX_PER_HOUR}=N.",
                       remaining=0)

    # 5. Delivery — repl_inject owns pane resolution and the busy/verb decision.
    #    Fail-closed pre-flight first: the audit log is the only place the
    #    hourly count lives, so a nudge that could not be recorded is a nudge
    #    that cannot be rate-limited. Refuse before touching a pane.
    if not audit_writable():
        return outcome(False, REASON_AUDIT,
                       f"cannot append to the audit log at {audit_path()} — the "
                       f"rate limit would be unenforceable, so nothing was sent. "
                       f"Fix the directory (or set HSCC_DIR) and retry.")
    repl = _load_repl_inject()
    if repl is None:
        return outcome(False, REASON_NO_REPL,
                       "repl_inject is not importable — the hscc-api plugin must "
                       "be deployed next to hscc-cluster for orch_message.")
    body = compose_body(sender, message, ref_card)
    try:
        # mode="auto" is the ONLY mode this tool uses: /queue while the target
        # is busy, plain when idle. 'steer' is never chosen from here.
        receipt = repl.inject(to, body, mode="auto")
    except Exception as exc:  # InjectError kinds, plus any tmux-side failure
        kind = getattr(exc, "kind", None)
        reason = _INJECT_KIND_REASON.get(kind, REASON_TRANSPORT)
        return outcome(False, reason, str(exc) or type(exc).__name__)

    verb = receipt.get("verb")
    if verb is None:
        # Older repl_inject (pre-parity) receipts carry `mode` but no `verb`.
        verb = _verb_for_mode(repl, receipt.get("mode") or "")
    remaining = max(limit - (used + 1), 0)
    return outcome(True, REASON_SENT,
                   f"queued to {to}" if receipt.get("mode") == "queue"
                   else f"delivered to {to}",
                   sent=True, verb=verb, mode=receipt.get("mode"),
                   pane=receipt.get("pane"), target=receipt.get("target"),
                   busy=receipt.get("busy"), remaining=remaining)

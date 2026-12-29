"""orch-waker — the built-in orchestrator waker (W1 core + W2 delivery).

Card events (a card completing, blocking, crashing, asking for review) never
wake an orchestrator REPL today: ``kanban notify+wake`` only reaches gateway
chat platforms (zero subscribers), there is no wait tool, and the orch SOUL
bans polling — so blocked/done cards sit until someone types. This module is
the event-scan/decision half of the built-in fix (W1 of 4: W2 wires delivery,
W3 the daemon loop, W4 the docs).

REFERENCE SPEC: the operator's live stopgap ``~/bin/orch-waker``. This core is
behavior-identical to it — same event kinds, same describe formats, same
debounce/rate-limit rules, same tail-start-on-first-sight — and it reads the
stopgap's state file schema *verbatim* (``{"last", "pending", "sent"}``), so
retiring the stopgap is just pointing the daemon at ``~/.hscc/state/
orch_waker.json`` (the takeover is seamless: the first tick continues exactly
where the stopgap left off).

Purity contract (this module and nothing else in W1):
  * ZERO side effects beyond the state file — no subprocess, no tmux, no
    network — and exactly ONE write to a kanban.db: an additive row in the
    ``kanban_wake_claims`` table this waker is a citizen of (t_2cd692f0,
    hermes-agent#152206 §3.1), taken through hermes' own helpers on the tick
    that sends a wake. Every other board connection — the scan, the cursor
    ledger, the claim read — is opened ``mode=ro``, and tasks, events, runs and
    subscriptions are still NEVER written from here: the waker observes a board
    and records only who owes the wake.
  * The clock is injected (``now`` argument), delivery is an injected
    callable (``inject``), orch resolution is an injected callable
    (``has_orch``), and the paused-board set is an injected collection —
    so the whole module tests offline and W2/W3 supply the real seams.
  * No delivery, no paused-file reading, no profile resolution HERE: W2
    owns those (it passes them in as arguments).

Board enumeration is NOT owned here (GAP-C-1, audit C): discovery goes through
the repo's single enumeration seam — ``autodown.board_db_paths``, the read-only
PATH view of Hermes' own ``kanban_db.list_boards()`` — so this module never
listdirs ``~/.hermes/kanban/boards`` or re-derives hermes' path rules. What it
DOES own is how it then opens what the seam reported: it does not reuse
``kanban_db.connect_closing``, because that opens read-write and runs
schema-init/migrations — a pure waker must not be able to mutate a board, so it
opens the reported paths as read-only URIs itself (the ONE exception is
:class:`BoardWakeClaim`'s writes, which open ``mode=rw`` directly — never the
bare path, so a missing board fails instead of being created, and no
schema-init or migration path is reachable from here either). Board resolution
stays injectable (``boards=`` dict or slug list) so tests and W2 fully control
the target set.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from pathlib import Path

LOG = logging.getLogger(__name__)

#: Poll cadence the daemon loop (W3) should call ``tick`` on. Exported here
#: so the stopgap's tuning lives in exactly one place in the built-in.
POLL_S = 30
#: A board nudges only once its OLDEST pending line is this old — batches a
#: burst of events into one nudge instead of one per card.
DEBOUNCE_S = 90
#: Minimum seconds between two nudges to the same board; while suppressed,
#: events keep accumulating in ``pending`` (nothing is lost).
MIN_GAP_S = 300
#: Per-board sqlite open/query budget; an unreadable board is skipped, never
#: allowed to stall the loop.
SQLITE_TIMEOUT_S = 2.0
#: State key holding per-board consecutive-delivery-failure bookkeeping
#: ``{board: {"n": int, "since": ts}}`` (card t_f1122b7a, FIX 2). It lives in
#: the waker's OWN document next to the stopgap keys — the daemon's stream
#: stamp merges exactly :data:`_OWNED_KEYS`, so a counter written here survives
#: the per-tick stamp (the t_fa9a2faf collision) and nothing else picks it up.
FAIL_STATE_KEY = "fail"
#: State key holding the fingerprint of the ``orch_map`` the waker last saw
#: (card t_f1122b7a). Its only job is to detect an operator edit to the map and
#: reset the per-board failure counters then — see :func:`map_fingerprint`.
MAP_STATE_KEY = "orch_map_fp"
#: Consecutive failed delivery attempts that arm the backoff (config knob
#: ``fail_threshold``, default 3).
DEFAULT_FAIL_THRESHOLD = 3
#: Seconds a board stays skipped once the backoff is armed (config knob
#: ``backoff_s``, default 900 = 30 daemon ticks). The measured failure was an
#: identical audit line every 30 s forever; one line per window instead.
DEFAULT_BACKOFF_S = 900
#: State key holding the per-board PANE-LESS SKIP bookkeeping
#: ``{board: {"at": ts, "profile": name, "reason": str, "n": int}}``
#: (card t_7b2d3dba). Same document and same reasoning as :data:`FAIL_STATE_KEY`:
#: the stream stamp merges exactly :data:`_OWNED_KEYS`, so a skip recorded here
#: survives the per-tick stamp and the log stays rate-limited to one line per
#: window instead of one per 30 s tick.
PANELESS_STATE_KEY = "paneless"
#: Stable vocabulary — goes into the state document, the tick report and the
#: stream message, so a doctor/verify row added later greps these, not prose.
#: ``retired-orch-profile``: the profile's own ``SOUL.md`` carries
#: ``main_orch.RETIRED_MARKER`` — hscc's migration retired it in place and the
#: retirement text says outright "do not create, dispatch or claim work here".
#: ``legacy-cluster-identity``: the target is one of ``main_orch``'s exported
#: legacy cluster-wide identities on the board the main orchestrator now owns
#: (the same retirement, recorded by identity rather than by SOUL text).
REASON_RETIRED_PROFILE = "retired-orch-profile"
REASON_LEGACY_IDENTITY = "legacy-cluster-identity"
#: t_a5970748 — the THIRD terminal skip: a nudge target with a CONFIRMED zero
#: pane count (measured — the same half (A) as the two above) that has ALSO
#: failed ``fail_threshold`` consecutive delivery attempts. The persistence
#: count is the second half, and it is what separates this from the ordinary
#: dead-pane case t_f1122b7a was built for: a pane briefly gone must keep
#: retrying so it gets its batch back, but a profile that has been tried,
#: failed, and been measured pane-less again is a permanently-unreachable
#: target — retrying it on the 30 s poll is the anti-pattern that turned one
#: bad owner mapping into 2,203 audit lines with zero successes. A board in
#: this state is PARKED: ONE alarm, the batch advances (drains — the watermark
#: has already passed, exactly as for the two reasons above), and the retry
#: clock NEVER re-arms. Release requires positive evidence: a pane SEEN for
#: this profile, or the resolved target no longer being the parked one (an
#: operator ``orch_map`` remap releases the park on its very next tick).
REASON_NO_PANE_PERSISTENT = "no-pane-persistent"
#: The FOURTH reason (FIX W2-4, t_fa5c6ab5) — and the only TRANSIENT one:
#: zero panes AND the target's profile directory was created inside the
#: first-run grace window. This is a fresh ``<board>-orch`` from
#: ``hscc project new`` whose operator has not opened its pane yet — the
#: exact state ``project new`` leaves behind by construction, which is how
#: the orchpad ~2200-failed-wake loop was BORN (t_a5970748). Unlike the two
#: retirement reasons, :func:`tick` DEFERS on this one: the batch is KEPT
#: (pending), nothing is attempted, and the accumulated wake goes out the
#: moment a pane appears, or normal retry resumes when the grace expires.
REASON_FRESH_GRACE = "fresh-orch-grace"
#: How long a never-paned fresh profile earns that deferral, seconds from the
#: profile directory's creation (FIX W2-4). One day covers "created at 10:00,
#: operator opens the pane when they next sit down"; after it the board
#: belongs to the ordinary retry/backoff path — the grace is bounded, never
#: a permanent mute.
DEFAULT_FRESH_GRACE_S = 86_400
#: Longest tail of distinct event lines in one nudge before "+N more".
MAX_LINES = 6
#: Truncation budgets (stopgap-identical).
REASON_MAX = 140
TITLE_MAX = 70
#: Bytes of a profile's ``SOUL.md`` scanned for the retirement marker
#: (:func:`profile_is_retired`). The block the migration writes is a few hundred
#: bytes and lands in the file's first lines, and every profile SOUL on this
#: install is well under 100 KB — this is a per-tick read inside a 30 s loop, so
#: it gets an explicit ceiling instead of "read the whole thing forever".
RETIREMENT_SCAN_MAX = 262_144

#: The event kinds an orchestrator must act on. Everything else (spawned,
#: reclaimed, decomposed, comment, heartbeat, unknown future kinds) stays
#: invisible to the waker.
KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out",
         "spawn_failed", "review_requested", "block_loop_detected",
         "queue_landed")

#: Human label per kind in the nudge line. ``blocked`` is special-cased in
#: ``describe`` (it carries the block reason).
LABEL = {
    "completed": "done",
    "gave_up": "GAVE UP",
    "crashed": "CRASHED",
    "timed_out": "timed out",
    "spawn_failed": "spawn failed",
    "review_requested": "review requested",
    "block_loop_detected": "block loop",
    # Special-cased in ``describe`` (it carries the PR number + merge SHA).
    "queue_landed": "queue landed",
}

DEFAULT_BOARD = "default"

#: Path TEMPLATES resolved via ``os.path.expanduser`` AT CALL TIME (never at
#: import), matching update_check.py — the suite's autouse fixture redirects
#: ``~/.hscc`` at runtime and rebinds module constants; baking expanduser in
#: here would defeat both halves of that isolation.
DEFAULT_STATE_PATH = "~/.hscc/state/orch_waker.json"
#: Where orchestrator PROFILES live (``resolve_orch``). Board DB discovery is NOT
#: derived from this any more — GAP-C-1 moved enumeration to Hermes' own
#: ``list_boards`` via ``autodown.board_db_paths``, which resolves its root
#: through ``hermes_cli.kanban_db.kanban_home()`` (``HERMES_KANBAN_HOME``).
DEFAULT_HERMES_HOME = "~/.hermes"

_STATE_KEYS = ("last", "pending", "sent")
#: The state keys the waker OWNS in the shared document: the stopgap scan keys
#: plus its own failure bookkeeping (:data:`FAIL_STATE_KEY`), the last-seen
#: ``orch_map`` fingerprint (:data:`MAP_STATE_KEY`, t_f1122b7a) and the
#: pane-less skip bookkeeping (:data:`PANELESS_STATE_KEY`, t_7b2d3dba). These —
#: and ONLY these — are what :func:`_owned_state_keys` carries across the daemon's
#: stream stamp, so the backoff counters can never be erased the way the stamp
#: once erased ``last`` (t_fa9a2faf). Anything else in the document is foreign
#: to the waker and is left alone.
_OWNED_KEYS = _STATE_KEYS + (FAIL_STATE_KEY, MAP_STATE_KEY, PANELESS_STATE_KEY)


def _resolve(path) -> str:
    return os.path.expanduser(str(path))


def empty_state() -> dict:
    """Fresh waker state — exactly the stopgap's schema, nothing more."""
    return {"last": {}, "pending": {}, "sent": {}}


def load_state(state_path=None) -> dict:
    """Read the stopgap-shaped state file; unreadable/corrupt -> fresh state.

    A fresh state means every board first-sights and tail-starts, so a lost
    state file can never cause a backlog flood. A *present but unparseable*
    file is logged, because silently resetting it would drop pending batches.

    The waker's OWN extra keys (:data:`FAIL_STATE_KEY`, :data:`MAP_STATE_KEY`,
    :data:`PANELESS_STATE_KEY`) are validated here but never CREATED: a
    hand-edited or foreign value in one of them is dropped rather than trusted,
    and an absent one stays absent so a
    healthy board's document stays exactly the stopgap's three keys
    (``test_state_file_is_exactly_the_stopgap_schema``). Read every use site
    through :func:`fail_state`, :func:`paneless_state` and the validated
    ``st.get(MAP_STATE_KEY)`` in :func:`tick`.
    """
    path = _resolve(state_path or DEFAULT_STATE_PATH)
    try:
        with open(path) as f:
            st = json.load(f)
    except FileNotFoundError:
        return empty_state()
    except (OSError, ValueError) as e:
        LOG.warning("orch-waker: state %s unreadable (%s) — starting fresh", path, e)
        return empty_state()
    if not isinstance(st, dict):
        LOG.warning("orch-waker: state %s is not an object — starting fresh", path)
        return empty_state()
    for key in _STATE_KEYS:
        if not isinstance(st.get(key), dict):
            st[key] = {}
    if not isinstance(st.get(FAIL_STATE_KEY), dict):
        st.pop(FAIL_STATE_KEY, None)
    if not isinstance(st.get(PANELESS_STATE_KEY), dict):
        st.pop(PANELESS_STATE_KEY, None)
    if not isinstance(st.get(MAP_STATE_KEY), str):
        st.pop(MAP_STATE_KEY, None)
    return st


def fail_state(st: dict) -> dict:
    """The validated per-board failure map from a loaded state document.

    ``{board: {"n": int, "at": ts}}`` — ``n`` consecutive failed delivery
    attempts, ``at`` the timestamp of the most recent one (the moment the
    backoff window started). Malformed entries are dropped rather than trusted:
    a counter that cannot be parsed must never arm a backoff, and must never
    crash the loop.
    """
    out = {}
    raw = st.get(FAIL_STATE_KEY)
    if not isinstance(raw, dict):
        return out
    for board, ent in raw.items():
        if not isinstance(ent, dict):
            continue
        n, at = ent.get("n"), ent.get("at")
        if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
            continue
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        out[str(board)] = {"n": n, "at": float(at)}
    return out


def paneless_state(st: dict) -> dict:
    """The validated per-board pane-less skip map from a loaded state document.

    ``{board: {"at": ts, "profile": name, "reason": str, "n": int}}`` — ``at``
    the moment this board's skip was last (re)announced, which is what keeps the
    LOG line to one per ``backoff_s`` window instead of one per 30 s tick;
    ``n`` the number of ticks that skip has covered, so an operator reading
    ``hscc orch waker status`` sees how long the board has been inert, not just
    that it is. Malformed entries are dropped rather than trusted, exactly as in
    :func:`fail_state`: a record that cannot be parsed must never mute a board
    and must never crash the loop.
    """
    out = {}
    raw = st.get(PANELESS_STATE_KEY)
    if not isinstance(raw, dict):
        return out
    for board, ent in raw.items():
        if not isinstance(ent, dict):
            continue
        at, n = ent.get("at"), ent.get("n")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
            continue
        out[str(board)] = {
            "at": float(at), "n": n,
            "profile": str(ent.get("profile") or ""),
            "reason": str(ent.get("reason") or ""),
        }
    return out


def map_fingerprint(orch_map) -> str:
    """A stable string for an ``orch_map`` — the change detector, nothing more.

    Stored under :data:`MAP_STATE_KEY` so a tick can tell "the operator edited
    the map" from "the map is the same as last tick". ``json.dumps(sort_keys=)``
    rather than ``str(dict)``: the same map must fingerprint identically however
    the JSON happened to parse, and a non-serialisable junk value must produce a
    fingerprint (a distinct one), never an exception in the middle of a tick.
    """
    try:
        return json.dumps(orch_map if isinstance(orch_map, dict) else {},
                          sort_keys=True, default=str)
    except (TypeError, ValueError):  # pragma: no cover — default=str covers it
        return "<unfingerprintable>"


def backoff_seconds_left(ent, now, backoff_s=DEFAULT_BACKOFF_S,
                         fail_threshold=DEFAULT_FAIL_THRESHOLD) -> float:
    """Seconds this board must still be skipped (0.0 when not in backoff).

    Armed ONLY once ``n`` has reached ``fail_threshold`` — a board on its first
    or second failure is still in the normal retry path (that is the pre-existing
    pending-retry behaviour, and a transient tmux hiccup must not cost the
    operator a window). Once armed, the window runs ``backoff_s`` from the LAST
    failure, so a board that fails again after a window expired gets a fresh
    window rather than a second chance every tick.
    """
    if not ent or backoff_s <= 0 or ent["n"] < fail_threshold:
        return 0.0
    left = float(backoff_s) - (float(now) - float(ent["at"]))
    return left if left > 0 else 0.0


def paneless_reason(pane_count, retired=False, legacy_identity=False,
                    fresh_grace=False):
    """Why a nudge to this orchestrator target can NEVER land right now, or ``None``.

    THE TWO-HALF RULE (t_7b2d3dba). A board is skipped only when BOTH hold:

      * (A) a pane sweep that SUCCEEDED counted ZERO panes running the target
        profile — measured, not assumed; and
      * (B) no pane is EXPECTED for that profile, evidenced by hscc's OWN
        retirement record: ``retired`` = the profile's ``SOUL.md`` carries
        ``main_orch.RETIRED_MARKER`` (the migration retired it in place, and the
        text it writes says outright "do not create, dispatch or claim work
        here"); ``legacy_identity`` = the target is one of ``main_orch``'s
        exported legacy cluster-wide identities on the board the main
        orchestrator now owns.

    Either half ALONE returns ``None`` — i.e. keep nudging — and that is the
    point of the conjunction:

      * (A) alone is the ordinary dead-pane case t_f1122b7a already owns: the
        operator's own orchestrator pane, briefly gone. Retrying (bounded by
        the backoff) is right, because when they reopen it the accumulated
        batch must still go out. Silencing it would lose the wake.
      * (B) alone would blind a nudge that still WORKS: a retired profile with a
        pane open in tmux can be talked to, and a label must never switch off a
        delivery that lands.

    THE THIRD, TRANSIENT EVIDENCE (FIX W2-4, t_fa5c6ab5): (A) + ``fresh_grace``
    — the target's profile directory was created inside the first-run grace
    window — returns :data:`REASON_FRESH_GRACE`. It joins the skip VERDICT but
    not the skip CONSEQUENCE: :func:`tick` treats that one reason specially and
    DEFERS instead of draining, because a never-paned fresh orch from
    ``project new`` is expected to have a pane the moment the operator follows
    the printed checklist, and the wakes it missed during grace must still go
    out then. It is bounded twice over — a pane appearing, or the directory
    ageing past the window — so it can never become a permanent mute.

    A FAILED sweep is not "zero panes": blindness is unknown and unknown never
    skips. The caller enforces that (:func:`make_paneless_checker`); this
    function takes a count and three booleans instead of doing the reading
    itself, which is what makes the verdict testable with no tmux in the
    process at all.
    """
    if pane_count != 0:
        return None
    if retired:
        return REASON_RETIRED_PROFILE
    if legacy_identity:
        return REASON_LEGACY_IDENTITY
    if fresh_grace:
        return REASON_FRESH_GRACE
    return None


def _stream_state_path() -> str:
    """The daemon stream-state file this stream writes its stamp into.

    Read through ``state.STATE_DIR`` AT CALL TIME (not the import-time value)
    so the suite's per-test redirect is honoured, exactly like the writers.
    """
    from . import state as _state
    return os.path.join(_state.STATE_DIR, f"{STREAM_NAME}.json")


def _owned_state_keys(state_path=None) -> dict:
    """The waker's OWN keys (:data:`_OWNED_KEYS`) currently on disk.

    ``{}`` when the file is absent, unreadable or not an object — the stamp
    then lands alone, which is what it would have been anyway.

    The keys beyond the stopgap's three are the waker's own bookkeeping
    (t_f1122b7a, t_7b2d3dba) and they MUST ride the merge: the per-board failure
    counters, the ``orch_map`` fingerprint and the pane-less skip records all
    live in the same document the stream stamp rewrites every tick, so dropping
    any of them here would silently disarm the mechanism it exists for — the
    dead-pane backoff the same way the pre-t_fa9a2faf stamp silently disarmed
    the batching.
    """
    try:
        with open(_resolve(state_path or DEFAULT_STATE_PATH)) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    out = {k: doc[k] for k in _STATE_KEYS if isinstance(doc.get(k), dict)}
    if isinstance(doc.get(FAIL_STATE_KEY), dict):
        out[FAIL_STATE_KEY] = doc[FAIL_STATE_KEY]
    if isinstance(doc.get(PANELESS_STATE_KEY), dict):
        out[PANELESS_STATE_KEY] = doc[PANELESS_STATE_KEY]
    if isinstance(doc.get(MAP_STATE_KEY), str):
        out[MAP_STATE_KEY] = doc[MAP_STATE_KEY]
    return out


def stamp_entry(state_path=None, entry=None) -> dict:
    """The document the stream stamp writes: the stamp OVER the scan state.

    THE COLLISION (t_fa9a2faf). ``DEFAULT_STATE_PATH`` and the daemon's stream
    file for ``STREAM_NAME`` are the SAME path — ``~/.hscc/state/orch_waker.json``
    — and :func:`hscc_daemon.state.write_state` writes the whole document, so a
    bare ``write_state(STREAM_NAME, entry)`` erased the scan state's
    ``last``/``pending``/``sent`` every tick. Consequence: every board
    re-first-sighted (and tail-started) on every tick, batches never aged into
    a nudge, and the stream + doctor still read healthy — a silently inert
    waker.

    So the stamp is MERGED, not dropped in: this returns the scan-state keys
    read from the file plus the stamp fields on top. The reverse half is
    already free — :func:`load_state` ignores unknown top-level keys and
    :func:`save_state` writes back the dict it loaded, so the stamp's
    ``last_tick``/``ok``/``message`` survive the scan write untouched. One
    document, both readers, and the stopgap takeover file
    (``state/orch_waker.json``) stays the hand-off format W1 promised.

    Only the keys the waker owns are carried forward — the three scan keys plus
    its own failure bookkeeping (:data:`_OWNED_KEYS`) — never a previous stamp's
    fields: a ``disabled``/``poll_gate`` tick must not keep advertising the
    ``nudged``/``decisions`` counters of the last real scan.

    The read-modify-write is racey by construction (two writers, last one
    wins per key set), and that is acceptable here: this stream's thread is
    the ONLY writer of the stamp keys and the only writer of the scan keys
    (through :func:`save_state`), and they are the same thread — so it cannot
    race itself. An external writer (a still-running stopgap) can interleave;
    the loss is bounded to keys that process owns and is strictly smaller than
    what the pre-fix clobber destroyed.

    When the two paths do NOT resolve to the same file there is nothing to
    merge (merging would only copy scan state into a second file), so the
    stamp goes out alone.
    """
    entry = dict(entry or {})
    stream_path = _stream_state_path()
    own_path = _resolve(state_path or DEFAULT_STATE_PATH)
    try:
        same_file = os.path.realpath(stream_path) == os.path.realpath(own_path)
    except OSError:  # pragma: no cover — realpath on a valid path
        same_file = False
    if not same_file:
        return entry
    merged = _owned_state_keys(own_path)
    merged.update(entry)
    return merged


def save_state(st: dict, state_path=None) -> None:
    """tmp + os.replace atomic write of the state file (stopgap mechanism)."""
    path = _resolve(state_path or DEFAULT_STATE_PATH)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def board_enumeration(boards_dir=None, hermes_home=None) -> dict:
    """``{"boards": {slug: kanban.db path}, "unevaluable": bool}``.

    GAP-C-1 (audit C): this no longer enumerates. Board discovery is owned by
    Hermes (``hermes_cli.kanban_db.list_boards``) reached through the repo's
    single seam — :func:`hscc_daemon.autodown.board_db_paths`, the read-only
    PATH view of ``_enum_board_names``. What stays here is only the waker's own
    *policy* on top of that enumeration:

      * every board the seam reports (``default`` included — Hermes resolves it
        to the legacy ``~/.hermes/kanban.db``, which is why the stopgap missed
        it and this module never may);
      * only boards whose DB file actually exists — a board hermes reports but
        whose file is gone would fail every scan, and the waker's rule is to
        skip an unreadable board, not raise on it;
      * archived boards are excluded (the seam's default): a board parked under
        ``boards/_archived/`` has no orchestrator to wake.

    ``unevaluable`` is True when the seam reported NO board because Hermes'
    kanban library could not be reached at all. That distinction is the whole
    point of this function: an empty board set is a legitimate state (a fresh
    install with one empty board) but it is ALSO what an unreachable Hermes
    looks like, and a waker that reads "no boards" from "cannot see the boards"
    is the silent-inert failure this feature has already shipped once
    (t_fa9a2faf). :func:`tick` reports unevaluable instead of scanning nothing;
    :func:`waker_tick` stamps the stream ``ok: False`` on it so doctor and
    verify see a degraded waker rather than a healthy one.

    ``boards_dir`` / ``hermes_home`` are accepted and IGNORED (deprecated
    shims — callers and tests that pinned them no longer control discovery;
    discovery is Hermes' and cannot be pointed at a second root).
    """
    from . import autodown
    try:
        paths = autodown.board_db_paths()
    except Exception as e:  # noqa: BLE001 — a waker never dies on enumeration
        LOG.warning("orch-waker: board enumeration failed (%s) — treating as "
                    "unevaluable", e)
        return {"boards": {}, "unevaluable": True}
    boards = {str(slug): db for slug, db in paths.items()
              if db and os.path.exists(_resolve(db))}
    state = autodown.kanban_check_state()
    unevaluable = not paths and bool(state) and state.get("ok") is False
    return {"boards": boards, "unevaluable": unevaluable}


def enumerate_boards(boards_dir=None, hermes_home=None) -> dict:
    """``{slug: kanban.db path}`` — see :func:`board_enumeration`.

    Kept as the name-shaped convenience wrapper (and for callers that already
    import it); it drops the ``unevaluable`` bit, so use
    :func:`board_enumeration` when an empty result needs interpreting.
    """
    return board_enumeration(boards_dir, hermes_home)["boards"]


def scan_board(db_path, after_id):
    """New events + the board's current MAX(event id). Raises sqlite3.Error.

    ``mode=ro`` URI + 2s timeout: the waker can observe a board but never
    mutate, migrate, or even touch its WAL/schema-init path.
    """
    uri = Path(_resolve(db_path)).absolute().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_S)
    try:
        marks = ",".join("?" * len(KINDS))
        rows = conn.execute(
            f"""
            SELECT e.id, e.task_id, e.run_id, e.kind, e.payload, e.created_at, t.title
            FROM task_events e LEFT JOIN tasks t ON t.id = e.task_id
            WHERE e.id > ? AND e.kind IN ({marks}) ORDER BY e.id""",
            (after_id, *KINDS)).fetchall()
        top = conn.execute("SELECT COALESCE(MAX(id),0) FROM task_events").fetchone()[0]
    finally:
        conn.close()
    return rows, top


def describe(ev):
    """One nudge line for an event row, or None when it must not wake.

    Row shape is ``scan_board``'s SELECT: (id, task_id, run_id, kind, payload,
    created_at, title). A ``blocked`` raised WITHOUT a run_id was raised by
    the orchestrator (or the operator) themselves — the orch does not need to
    be woken for its own action — so it is skipped. Worker-raised blocks
    (run_id NOT NULL) carry their payload reason, newline-flattened and cut
    to REASON_MAX.
    """
    _id, task, run_id, kind, payload, _at, title = ev
    if kind == "blocked" and run_id is None:
        return None
    label = LABEL.get(kind, kind)
    if kind == "blocked":
        try:
            reason = (json.loads(payload or "{}").get("reason") or "").replace("\n", " ")
        except (ValueError, AttributeError):
            reason = ""
        label = f"BLOCKED: {reason[:REASON_MAX]}" if reason else "BLOCKED"
    elif kind == "queue_landed":
        # The PR number and short SHA are the actionable facts of a landing;
        # the card title stays as the generic suffix. Written by
        # merge_queue._emit_landing_wake; a malformed payload degrades to
        # the plain LABEL rather than swallowing the wake.
        try:
            p = json.loads(payload or "{}")
        except (ValueError, AttributeError):
            p = {}
        bits = []
        if p.get("pr"):
            bits.append(f"PR #{p['pr']}")
        sha = str(p.get("sha") or "")
        if sha:
            bits.append(f"@{sha[:8]}")
        if bits:
            label = f"{label} {' '.join(bits)}"
    return f"{task} {label} — {(title or '')[:TITLE_MAX]}"


def build_message(board: str, pending) -> str:
    """The nudge text for one board's batch (stopgap format, byte-exact)."""
    uniq = list(dict.fromkeys(p[1] for p in pending))
    return (f"[orch-waker] board {board}: " + " · ".join(uniq[:MAX_LINES])
            + (f" · +{len(uniq) - MAX_LINES} more" if len(uniq) > MAX_LINES else "")
            + " — review/merge/unblock as needed, then carry on.")


# ── cross-channel wake dedupe (t_ff520296) ─────────────────────────────────
# ONE kanban state change used to cost the orchestrator TWO wakes, because two
# emitters read the same ``task_events`` row and each decided on its own:
#
#   * hermes' gateway kanban notifier — ``gateway/kanban_watchers_notifier.py``
#     ``build_wake_text()`` -> ``deliver_wake``. It dedupes per SUBSCRIPTION on
#     ``kanban_notify_subs.last_event_id``, advanced atomically by
#     ``hermes_cli.kanban_db_notify.claim_unseen_events_for_sub``.
#   * this waker — which deduped only per BOARD on the scan watermark
#     ``st["last"][board]``, and whose ``pending`` held rendered TEXT lines, so
#     after a nudge it had forgotten which events it delivered.
#
# The notifier is hermes-owned and cannot be changed from this repo, so the
# dedupe lands here, on OUR side, and it consults the durable record the other
# emitter already keeps: its own subscription cursor, in the SAME board DB this
# module already opens read-only. No second ledger is invented.
#
# Suppression is by EVENT IDENTITY — (task, kind, event created_at, event id) —
# never by wall-clock proximity and never by task status, so two genuine state
# changes one second apart stay two wakes, and a ``done`` card nobody delivered
# still wakes (crash, missed tick, gateway down).
#: ``delivery_mode`` values that make the gateway notifier WAKE an agent (hermes
#: ``kanban_db_notify._NOTIFY_DELIVERY_MODES``). A plain ``notify`` sub only
#: sends a chat ping — nobody takes a turn, so its cursor proves nothing.
GATEWAY_WAKE_MODES = ("notify+wake", "wake")
#: Event kinds the gateway notifier can actually wake for: hermes'
#: ``_WAKE_KINDS`` ∩ ``_EVENT_FORMATTERS``. Deliberately NARROWER than
#: :data:`KINDS` — ``spawn_failed`` is ours alone, and the notifier's cursor
#: advances silently past kinds it has no formatter for. Suppressing on a kind
#: the gateway never wakes for would drop the only copy of that wake, which is
#: the silent-inert failure class this module has already shipped once.
GATEWAY_WAKE_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out",
                      "review_requested", "changes_requested",
                      "block_loop_detected")
#: Hermes' per-subscription notification table (in every board DB). Read-only
#: here, as every board read is: the only thing this module ever writes to a
#: board is an additive ``kanban_wake_claims`` row (see the purity contract and
#: :class:`BoardWakeClaim`) — never a subscription, a task or an event.
SUBS_TABLE = "kanban_notify_subs"
#: Columns :func:`gateway_wake_cursors` needs from that table; a board whose
#: schema lacks any of them yields "no knowledge" (fail-open), never a guess.
_SUBS_REQUIRED_COLUMNS = frozenset(
    ("task_id", "last_event_id", "created_at", "notifier_profile", "delivery_mode"))


def event_identity(ev) -> list:
    """Portable identity for one event row — the dedupe key, nothing else.

    ``[task_id, kind, created_at, event_id]`` from ``scan_board``'s SELECT. All
    four parts matter: the event id is what a cursor can be compared against,
    and (task, kind, created_at) is what a human reads in the suppression log
    and what survives a board DB being rebuilt under a new id sequence (where
    the id test simply stops matching — fail-open, the safe direction).
    """
    ev_id, task, _run_id, kind, _payload, created_at, _title = ev
    at = created_at if isinstance(created_at, (int, float)) else 0
    try:
        ev_id = int(ev_id)
    except (TypeError, ValueError):
        ev_id = -1  # never compares equal to a real cursor: fail-open
    return [str(task), str(kind), int(at), ev_id]


def _clean_identity(raw):
    """Validate one persisted pending identity, or None when absent/malformed.

    A malformed identity does not poison the entry — it makes the entry
    UNSUPPRESSIBLE, so it goes out. Losing a dedupe is a doubled wake; trusting
    a junk identity is a dropped one.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    task, kind, at, ev_id = raw
    if not isinstance(task, str) or not isinstance(kind, str):
        return None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    if isinstance(ev_id, bool) or not isinstance(ev_id, int):
        return None
    return [task, str(kind), int(at), int(ev_id)]


def _clean_pending(entries):
    """Keep only well-formed ``[ts, line]`` (+ optional identity) entries.

    The stopgap's schema is ``[ts, line]`` and stays readable verbatim — the
    third element is additive, and an entry lacking one is never suppressed
    (fail-open). That covers the takeover file, a hand-edited state, and a
    rollback to a waker build that never writes identities at all.
    """
    out = []
    for e in entries or []:
        try:
            ts, line = e[0], e[1]
        except (TypeError, IndexError, KeyError):
            continue
        if not (isinstance(line, str) and isinstance(ts, (int, float))):
            continue
        ident = _clean_identity(e[2]) if len(e) > 2 else None
        out.append([ts, line, ident] if ident is not None else [ts, line])
    return out


def gateway_wake_cursors(db_path, tasks, orch_profile) -> dict:
    """``{task_id: [(claimed_through_event_id, sub_created_at), …]}`` for subs
    whose wake lands in ``orch_profile`` — the gateway's own delivery record.

    Read with the same discipline as :func:`scan_board` (``mode=ro`` URI,
    :data:`SQLITE_TIMEOUT_S`): the waker observes a board, it never mutates one.

    Three filters, each one there to stop this ledger from suppressing a wake
    the gateway never actually delivered:

      * ``notifier_profile = orch_profile`` — only a subscription whose wake is
        delivered INTO the orchestrator this waker would nudge counts. A human's
        Telegram sub says nothing about the orchestrator's pane.
      * ``delivery_mode`` ∈ :data:`GATEWAY_WAKE_MODES` — the notifier only takes
        a turn for those (``wake_agent``, notifier :518); a ``notify`` sub's
        cursor advances with no wake at all.
      * the row pair ``(last_event_id, created_at)`` is returned rather than a
        bare max, because :func:`gateway_already_delivered` must be able to
        reject a sub that was registered AFTER the event: ``add_notify_sub``
        seeds a new sub caught-up to ``MAX(id)``, and that cursor is a policy
        ("never replay history at boot"), not a delivery.

    Every failure path — missing table, older schema, locked DB, junk row —
    yields ``{}``, i.e. "I do not know", i.e. deliver. This function must never
    raise into the tick and must never guess.
    """
    tasks = [str(t) for t in (tasks or ()) if t]
    if not tasks or not orch_profile:
        return {}
    try:
        uri = Path(_resolve(db_path)).absolute().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_S)
    except (sqlite3.Error, OSError, ValueError):
        return {}
    try:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({SUBS_TABLE})")}
        if not _SUBS_REQUIRED_COLUMNS.issubset(cols):
            return {}
        marks = ",".join("?" * len(tasks))
        modes = ",".join("?" * len(GATEWAY_WAKE_MODES))
        rows = conn.execute(
            f"SELECT task_id, last_event_id, created_at FROM {SUBS_TABLE} "
            f"WHERE task_id IN ({marks}) AND notifier_profile = ? "
            f"AND delivery_mode IN ({modes})",
            (*tasks, str(orch_profile), *GATEWAY_WAKE_MODES)).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    out: dict = {}
    for task, claimed, sub_created in rows:
        try:
            out.setdefault(str(task), []).append(
                (int(claimed or 0), int(sub_created or 0)))
        except (TypeError, ValueError):
            continue
    return out


def gateway_already_delivered(ident, cursors) -> bool:
    """Has the gateway notifier already claimed THIS exact event for a wake?

    True only when some orchestrator-targeted wake sub of the same task was
    registered STRICTLY BEFORE the event (``sub_created < at``) and its cursor
    has passed the event id (``claimed >= ev_id``). Both halves are identity
    tests on the two rows; no two events are ever compared to each other and no
    wall-clock window is involved, so distinct events cannot collapse.

    The strict ``<`` is the fail-open half: a sub created in the same second as
    the event may have been seeded caught-up without ever delivering it, and a
    same-second sub that legitimately existed costs at most one doubled wake —
    the status quo — while the opposite choice drops wakes outright.

    Kinds outside :data:`GATEWAY_WAKE_KINDS` are never suppressed: the notifier
    has no wake path for them, so its cursor is not evidence of a delivery.
    """
    if not ident or not cursors:
        return False
    task, kind, at, ev_id = ident
    if kind not in GATEWAY_WAKE_KINDS:
        return False
    for claimed, sub_created in cursors.get(task, ()):
        if sub_created < at and claimed >= ev_id:
            return True
    return False


def _suppress_gateway_delivered(pend, db_path, profile, ledger):
    """``(kept, suppressed)`` — pending lines the gateway already woke for.

    Called at DELIVERY-DECISION time, not at scan time, which is what makes the
    rule hold in either order: the notifier claims on a ~5 s cadence while a
    batch cannot be sent before ``debounce_s`` has aged it, so by the moment
    this waker is about to speak, an event the gateway delivered is already
    claimed. Entries with no validated identity are kept (fail-open).
    """
    if not any(len(p) > 2 for p in pend):
        return pend, []
    tasks = sorted({p[2][0] for p in pend if len(p) > 2})
    try:
        cursors = ledger(db_path, tasks, profile) or {}
    except Exception as e:  # noqa: BLE001 — "cannot know" must mean "deliver"
        LOG.warning("orch-waker: gateway wake ledger unreadable (%s) — "
                    "delivering anyway; a doubled wake beats a dropped one", e)
        return pend, []
    if not cursors:
        return pend, []
    keep, gone = [], []
    for p in pend:
        if len(p) > 2 and gateway_already_delivered(p[2], cursors):
            gone.append(p[2])
        else:
            keep.append(p)
    return keep, gone


# --- Wake-once claim (hermes-agent#152206 §3.1) ----------------------------
#
# The cursor ledger above is the gateway notifier's OWN bookkeeping: it says
# "the notifier consumed this event", not "the orchestrator was woken" — a
# ``notify`` sub, a seeded catch-up cursor and a wake that raised all advance it.
# The board DB now carries the durable answer instead: ``kanban_wake_claims``,
# keyed by event identity alone — (profile, task_id, event_id), where
# ``event_id`` is the ``task_events.id`` every pending entry already carries in
# :func:`event_identity`. That table is HERMES': its lease, its CAS, its
# fail-open verdicts live in ``hermes_cli.kanban_db_notify`` and are tested
# there. What lives here is only the citizenship — call those four helpers with
# the right key, at the right moment, and treat every unknown as "deliver".
#
# The timing is the whole design:
#   * ``suppressions`` (read-only) runs at delivery-DECISION time, next to the
#     cursor ledger, so an event the other emitter already owes cannot hold the
#     batch open through the debounce and delay a line somebody does need;
#   * ``take`` runs after every gate, immediately BEFORE the keystroke — a
#     claim taken on a tick that then decides not to speak (debounce, min-gap,
#     armed backoff, ``inject=None``) would hold the lease and mute the gateway
#     notifier for ``lease_s`` for a wake nobody sent. That is a dropped wake
#     dressed as a dedupe, the one outcome this table exists to prevent;
#   * ``confirm`` only on an accepted wake, ``release`` on a refused one
#     (``WakeNotAccepted`` — here: an inject that returns falsy or raises), so a
#     dead pane leaves no row behind.
#: Name this emitter writes into ``kanban_wake_claims.emitter``. Distinct from
#: the gateway notifier's, because confirm/release are HOLDER-ONLY in hermes'
#: helpers: one shared name would let this waker settle (or delete) a lease it
#: never took, and a lease it took by name is the only thing that makes an
#: expired-lease take-over auditable.
WAKE_CLAIM_EMITTER = "hscc-orch-waker"
#: The four helpers this module borrows. A Hermes missing ANY of them is
#: treated as having none: a half-installed §3.1 would let this waker write
#: claims nobody else can read, which is a dedupe that dedupes nothing.
_WAKE_CLAIM_HELPERS = ("try_claim_wake", "confirm_wake", "release_wake",
                       "wake_already_claimed")
#: Sentinel: "resolve hermes at first use". ``lib=None`` means the opposite —
#: this caller KNOWS there are no helpers — so tests can pin the no-hermes
#: posture without depending on what happens to be installed on the host.
_AUTO = object()


def _load_wake_claim_lib(notify=None):
    """``hermes_cli.kanban_db_notify`` with its §3.1 helpers, or None.

    Reached through the repo's ONE hermes-import seam (``autodown.
    _load_kanban_db_or_default``), which resolves ``HERMES_AGENT_PATH`` /
    ``~/.hermes/hermes-agent`` and owns the ``sys.path`` dance — this module
    never touches the board DB's Python side by hand. Returns None (never
    raises) for a Hermes that predates §3.1: the waker then has no claim
    knowledge, which means it delivers — the same verdict as every other
    unknown here.

    ``notify`` is a test seam for the module itself.
    """
    if notify is None:  # noqa: SIM108 - the import is the point, not a lookup
        from . import autodown
        if autodown._load_kanban_db_or_default() is None:
            return None
        try:
            from hermes_cli import kanban_db_notify as notify  # noqa: PLC0415
        except Exception:
            return None
    for name in _WAKE_CLAIM_HELPERS:
        if not callable(getattr(notify, name, None)):
            return None
    return notify


def _claim_connect(db_path, *, write):
    """One connection to a board for the claim layer. Raises on any failure.

    ``mode=ro`` for reads (unchanged discipline) and ``mode=rw`` — never the
    bare path — for the claim writes: ``rw`` FAILS on a missing file instead of
    creating one, so a stale enumeration entry can never leave a phantom board
    DB behind, and the schema-init/migration path still never runs from here.

    ``row_factory = sqlite3.Row`` is NOT decoration — it is what makes this
    opener able to drive hermes' §3.1 helpers at all. Those helpers
    NAME-index their rows (``row["confirmed_at"]`` in ``_wake_claim_row``,
    ``int(r["event_id"])`` in ``wake_already_claimed``), and hermes' own
    connector sets exactly this factory (``kanban_db_connect.py``), so a row
    off a bare connection is a tuple and every claim READ raises
    ``TypeError: tuple indices must be integers or slices, not str``.
    ``TypeError`` is not a ``sqlite3.Error``, so it escapes
    hermes' ``_wake_claim_open`` fail-open and lands in
    :meth:`BoardWakeClaim._run`'s handler — which answers "nothing claimed,
    everything owed". That is the safe direction (no wake dropped) but it makes
    the whole cross-emitter dedupe silently inert, the failure class this
    module's own comments call out. Pinned by
    ``test_claim_connect_rows_are_name_indexed_like_hermes_opener``.
    """
    uri = Path(_resolve(db_path)).absolute().as_uri() + (
        "?mode=rw" if write else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    return conn


def _claim_key(ident):
    """The claim row's key for a pending identity, minus the profile.

    ``(task_id, event_id)`` — the pair is unique WITHIN one board DB (each
    board is its own sqlite file, and ``event_id`` is that file's
    ``task_events.id``), which is why the adapter addresses rows this way and
    why no board slug is needed.
    """
    return (ident[0], ident[3])


class BoardWakeClaim:
    """This waker's view of the board's ``kanban_wake_claims`` table.

    Plumbing, not policy: it opens the board, calls hermes' helper, and returns
    what hermes answered. It deliberately holds NO kind filter — deciding which
    kinds may be claimed belongs to the delivery decision
    (:func:`_suppress_claimed` / :func:`_claim_take`), exactly where
    :func:`gateway_already_delivered` already keeps its own, so the table is
    only ever asked about wake-bearing events.

    Every method fails open towards DELIVERING: a read that cannot happen
    suppresses nothing, and a write that cannot happen leaves the wake owed by
    US (deliver) rather than by an unseen holder (suppress). The except is
    deliberately broader than ``sqlite3.Error``: hermes' ``write_txn`` refuses a
    delegated-child context with ``PermissionError``, which is not a sqlite
    error and must not escape into the tick and cost an owed delivery.

    ``lib`` / ``connect`` are seams: tests pin the key and the fail-open
    verdicts without hermes installed, and never a real board.
    """

    def __init__(self, lib=_AUTO, connect=None, emitter=WAKE_CLAIM_EMITTER):
        self.lib = _load_wake_claim_lib() if lib is _AUTO else lib
        self.connect = connect or _claim_connect
        self.emitter = emitter

    def _run(self, db_path, *, write, what, op):
        """``what(conn)``, or None when anything about it failed.

        Returning None (not raising, not an empty answer) is what lets each
        caller pick ITS fail-open verdict: "suppress nothing" for a read is a
        different value from "owe it all" for a write.
        """
        if self.lib is None:
            return None
        conn = None
        try:
            conn = self.connect(db_path, write=write)
            return what(conn)
        except Exception as e:  # noqa: BLE001 — see the class docstring
            LOG.warning("orch-waker: wake claim %s unavailable on %s (%s) — "
                        "failing open towards delivering", op, db_path, e)
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def suppressions(self, db_path, profile, idents):
        """Keys (task, event) that must NOT be woken again for ``profile``.

        hermes' ``wake_already_claimed`` answers — a confirmed delivery
        suppresses, an unconfirmed lease only until it expires. No knowledge is
        the empty set, i.e. deliver.
        """
        if self.lib is None or not idents:
            return set()
        by_task: dict = {}
        for ident in idents:
            by_task.setdefault(ident[0], []).append(ident[3])
        lib = self.lib

        def what(conn):
            out = set()
            for task, event_ids in by_task.items():
                for ev_id in lib.wake_already_claimed(
                        conn, profile=profile, task_id=task,
                        event_ids=event_ids):
                    out.add((task, int(ev_id)))
            return out

        return self._run(db_path, write=False, what=what, op="read") or set()

    def take(self, db_path, profile, idents):
        """Keys this waker now holds a claim for — the ones it owes a wake.

        Not-held means a live lease or a confirmed delivery by the OTHER
        emitter, which is exactly the event to drop from this batch.
        """
        if self.lib is None or not idents:
            return {_claim_key(i) for i in idents}
        lib, emitter = self.lib, self.emitter

        def what(conn):
            got = set()
            for ident in idents:
                if lib.try_claim_wake(conn, profile=profile, task_id=ident[0],
                                      event_id=ident[3], emitter=emitter):
                    got.add(_claim_key(ident))
            return got

        res = self._run(db_path, write=True, what=what, op="claim")
        return {_claim_key(i) for i in idents} if res is None else res

    def confirm(self, db_path, profile, idents):
        """Settle the held claims as delivered (after the keystroke landed)."""
        if self.lib is None or not idents:
            return
        lib, emitter = self.lib, self.emitter

        def what(conn):
            for ident in idents:
                lib.confirm_wake(conn, profile=profile, task_id=ident[0],
                                 event_id=ident[3], emitter=emitter)
            return True

        self._run(db_path, write=True, what=what, op="confirm")

    def release(self, db_path, profile, idents):
        """Hand the held claims back — the send was refused, so the wake is
        owed again (by this waker on its next tick, or by the other emitter)."""
        if self.lib is None or not idents:
            return
        lib, emitter = self.lib, self.emitter

        def what(conn):
            for ident in idents:
                lib.release_wake(conn, profile=profile, task_id=ident[0],
                                 event_id=ident[3], emitter=emitter)
            return True

        self._run(db_path, write=True, what=what, op="release")


def _wake_claim_asked(pend):
    """Identities of ``pend`` that may be claimed at all.

    ONLY a kind the gateway notifier can actually wake for
    (:data:`GATEWAY_WAKE_KINDS`). ``spawn_failed`` is this waker's kind alone
    and a ``changes_requested``-style row the notifier has no formatter for is
    nobody's wake: claiming either one writes a row the other emitter will
    honour, which drops the only copy of that wake.
    """
    return [p[2] for p in pend
            if len(p) > 2 and p[2] and p[2][1] in GATEWAY_WAKE_KINDS]


def _suppress_claimed(pend, db_path, profile, claims):
    """``(kept, suppressed)`` — pending lines the wake-once table already owes.

    The claim-table twin of :func:`_suppress_gateway_delivered`, at the same
    moment (delivery-DECISION time, before the debounce math). Entries with no
    validated identity and entries whose kind the gateway never wakes for are
    kept unconditionally, and so is everything when the table cannot be read.
    """
    ask = _wake_claim_asked(pend)
    if not ask:
        return pend, []
    try:
        held = claims.suppressions(db_path, profile, ask) or set()
    except Exception as e:  # noqa: BLE001 — "cannot know" must mean "deliver"
        LOG.warning("orch-waker: wake-once claim table unreadable (%s) — "
                    "delivering anyway; a doubled wake beats a dropped one", e)
        return pend, []
    if not held:
        return pend, []
    keep, gone = [], []
    for p in pend:
        if len(p) > 2 and p[2] and p[2][1] in GATEWAY_WAKE_KINDS \
                and _claim_key(p[2]) in held:
            gone.append(p[2])
        else:
            keep.append(p)
    return keep, gone


def _claim_take(pend, db_path, profile, claims):
    """``(kept, suppressed)`` — take the claim for what is about to be sent.

    Called after every gate and immediately before the keystroke. A kept entry
    is one this waker now holds the claim for (and therefore owes, and will
    confirm or release in the same tick); a dropped one is an event the other
    emitter holds or has already delivered. An unreadable table leaves
    everything kept — we act as though the wake is ours, which is the direction
    that can only ever double a wake.
    """
    ask = _wake_claim_asked(pend)
    if not ask:
        return pend, []
    try:
        got = claims.take(db_path, profile, ask) or set()
    except Exception as e:  # noqa: BLE001 — "cannot claim" must mean "deliver"
        LOG.warning("orch-waker: wake-once claim could not be taken (%s) — "
                    "delivering anyway; a doubled wake beats a dropped one", e)
        return pend, []
    keep, gone = [], []
    for p in pend:
        if len(p) > 2 and p[2] and p[2][1] in GATEWAY_WAKE_KINDS \
                and _claim_key(p[2]) not in got:
            gone.append(p[2])
        else:
            keep.append(p)
    return keep, gone


def _probe_pane(board, profile, no_pane):
    """Ask the ``no_pane`` seam, never letting it raise into the tick.

    ``None`` on an absent seam or a raising seam — the same fail-open
    posture as every other read in this module: "cannot tell" is NOT
    "confirmed absent", and only a CONFIRMED absence may park a board.
    """
    if no_pane is None:
        return None
    try:
        return no_pane(profile)
    except Exception as e:  # noqa: BLE001 — unknown, never "absent"
        LOG.info("orch-waker %s -> %s: pane probe raised (%s) — unknown, "
                 "nothing is terminal about an unmeasured pane", board,
                 profile, e)
        return None


def tick(now=None, boards=None, paused=(), has_orch=None, inject=None,
         state_path=None, boards_dir=None, hermes_home=None,
         warned=None, debounce_s=DEBOUNCE_S, min_gap_s=MIN_GAP_S,
         report=None, orch_map=None, fail_threshold=DEFAULT_FAIL_THRESHOLD,
         backoff_s=DEFAULT_BACKOFF_S, wake_ledger=None, wake_claim=None,
         paneless=None, no_pane=None):
    """One waker pass: scan every board, batch/debounce/rate-limit, decide.

    Applies and PERSISTS the state file (the only side effect); returns the
    list of decisions made this pass, each ``{"board", "msg", "lines", "ok"}``
    where ``ok`` is None when delivery is not wired (``inject=None``, the W1
    default — the decision is reported and ``pending`` is kept so the caller
    can decide), True on a confirmed delivery (pending cleared, sent stamped)
    and False on a failed one (pending kept for the next tick).

    Injectable seams (all of W2/W3 plugs in here, tests use stubs):
      * ``now``          — the clock (defaults to ``time.time()``).
      * ``boards``       — dict ``{slug: db_path}`` or an iterable of slugs
                           resolved through ``enumerate_boards``; None scans
                           every enumerated board.
      * ``paused``       — slugs whose nudges are suppressed (W2 reads
                           kanban_paused.json). Their pending batches are
                           dropped; the last-id watermark still advances.
      * ``has_orch``     — ``board -> truthy target`` (W2 resolves the
                           ``<board>-orch`` profile); falsy/None suppresses
                           delivery the same way paused does. None = assume
                           every board has an orch.
      * ``inject``       — ``callable(board, msg) -> truthy on success``
                           (W2 wires repl_inject). Exceptions count as a
                           failed delivery, never a crash.
      * ``warned``       — a caller-owned set for once-per-board warning
                           across ticks; a fresh set (once per board per
                           tick) is used when omitted.
      * ``report``       — a caller-owned dict filled with the scan's
                           self-assessment: ``unevaluable=True`` when board
                           enumeration returned nothing because the kanban
                           lib was unreachable (empty is NOT the same fact as
                           blind — GAP-C-1 fail-closed distinction; the daemon
                           stamps its stream ``ok: False`` on it so a waker
                           that cannot see the boards never reads healthy),
                           and ``backoff=[{board, retry_in_s, failures}]`` for
                           every board currently skipped by the dead-pane
                           backoff (t_f1122b7a) so the daemon can name them in
                           its stream message.
      * ``orch_map``     — ``{board: profile}`` operator override (Wiring:
                           :func:`run_tick` / :func:`waker_tick` pass the
                           config value; the core stays pure). Passed through
                           to ``has_orch``/``inject`` only via the seams W2
                           owns — the core's behaviour here is the failure
                           counters and the reset-on-map-change rule, which
                           need to know when the operator edited the map.
      * ``fail_threshold`` / ``backoff_s``
                           — the dead-pane backoff (t_f1122b7a, FIX 2): after
                           ``fail_threshold`` CONSECUTIVE failed attempts to one
                           board, that board is skipped for ``backoff_s``
                           seconds — no inject attempt, therefore no audit line,
                           pending keeps batching. A success clears the board's
                           counter; so does an ``orch_map`` edit.
      * ``wake_ledger``    — ``(db_path, task_ids, orch_profile) ->
                           {task: [(claimed_through_id, sub_created_at), …]}``,
                           the gateway notifier's own delivery record (t_ff520296),
                           consulted at delivery time so ONE event wakes the
                           orchestrator ONCE. Defaults to
                           :func:`gateway_wake_cursors` (read-only board read,
                           same discipline as :func:`scan_board`); injectable so
                           tests and any other emitter own the answer. Every
                           failure path in it means "unknown" and therefore
                           DELIVER — the dedupe is fail-open by construction.
      * ``wake_claim``     — the board's ``kanban_wake_claims`` table (t_2cd692f0,
                           hermes-agent#152206 §3.1): the durable record of who
                           owes ``orch_profile`` a wake for THIS event, shared
                           with the gateway notifier. ``(db_path, profile,
                           idents)``-keyed methods ``suppressions`` / ``take`` /
                           ``confirm`` / ``release``; defaults to
                           :class:`BoardWakeClaim`, which borrows hermes' own
                           four helpers (same key, same lease, same fail-open
                           verdicts). Consulted at delivery time like the ledger
                           and for the same reason — ONE event, ONE orchestrator
                           wake — but for what the cursor cannot prove. Claimed
                           only on the tick that actually sends (see the block
                           comment in the loop); released on a refused send.
                           Injectable so tests own the answer without a Hermes
                           that has §3.1 installed.
      * ``paneless``       — ``(board, target) -> reason | None``: the
                           pane-expectation verdict for this board's nudge target
                           (t_7b2d3dba). A truthy ``reason`` means the target has
                           CONFIRMED zero panes AND no pane is expected for it —
                           hscc's own retirement record says so — so the nudge can
                           never land and the board is SKIPPED: ``pending`` is
                           drained, no inject, no audit line, no wake claim, no
                           decision. ``None`` (including the default, and
                           including every "cannot tell") leaves the board on the
                           existing retry/backoff path. Consulted LAST, after
                           every other delivery gate and before the claim is
                           taken — see the block comment in the loop.
                           :func:`make_paneless_checker` builds the real one.
      * ``no_pane``        — ``(profile) -> True | False | None``: the raw
                           pane-absence fact, without the expectation half
                           (t_a5970748). ``True`` = a sweep that SUCCEEDED
                           counted ZERO panes for this profile, ``False`` = the
                           sweep counted at least one, ``None`` = blind
                           (unknown — never terminal). Two consumers: the
                           failure branch parks a board (ONE alarm, batch
                           advanced, retry clock never re-arms) when
                           ``fail_threshold`` consecutive failures coincide
                           with ``True``, and a parked board's every future
                           batch drains instead of re-attempting until the
                           probe says ``False`` or the resolved target changes.
                           ``run_tick`` wires it off the SAME
                           :func:`make_paneless_checker` instance as
                           ``paneless`` (one ``hermes_panes()`` sweep per
                           pass, never one per seam); a caller bringing a
                           plain ``paneless`` callable without its ``.probe``
                           attribute keeps the pre-t_a5970748 behaviour
                           verbatim — no probe, no parking.
    """
    if now is None:
        import time
        now = time.time()
    if wake_ledger is None:
        wake_ledger = gateway_wake_cursors
    if wake_claim is None:
        wake_claim = BoardWakeClaim()
    st = load_state(state_path)
    if report is not None:
        report["unevaluable"] = False
        report.pop("backoff", None)
        report.pop("suppressed", None)
        report.pop("paneless", None)
    suppressed: list = []
    if boards is None:
        enum = board_enumeration(boards_dir, hermes_home)
        targets = enum["boards"]
        if report is not None and enum["unevaluable"]:
            report["unevaluable"] = True
    elif isinstance(boards, dict):
        targets = dict(boards)
    else:
        enum = board_enumeration(boards_dir, hermes_home)
        if report is not None and enum["unevaluable"]:
            report["unevaluable"] = True
        allb = enum["boards"]
        targets = {b: allb[b] for b in boards if b in allb}
    paused = set(paused or ())
    if warned is None:
        warned = set()

    # ── dead-pane backoff bookkeeping (t_f1122b7a, FIX 2) ──────────────────
    # A config knob is re-read every tick, so an operator editing `orch_map` is
    # a per-tick fact: when the fingerprint of the map differs from the one
    # stored in the state document, EVERY board's consecutive-failure counter is
    # dropped. That is what makes the fix usable — point the map at the right
    # profile and the waker retries immediately instead of honouring a window
    # armed against the old, wrong target.
    #
    # An ABSENT map key means the empty map, and the key is only ever WRITTEN
    # when the operator actually configured one — so the default state document
    # stays exactly the stopgap's three keys (W1's takeover promise). Both keys
    # are (re)written by the single block at the end of this pass.
    fails = fail_state(st)
    now_fp = map_fingerprint(orch_map)
    seen_fp = st.get(MAP_STATE_KEY)
    if not isinstance(seen_fp, str):
        seen_fp = map_fingerprint({})
    if now_fp != seen_fp:
        if fails:
            LOG.info("orch-waker: orch_map changed — resetting %d per-board "
                     "failure counter(s)", len(fails))
        fails = {}
    backoff_report = []
    # Pane-less skips (t_7b2d3dba), read through the same validator as the
    # failure counters: a malformed record must never mute a board.
    skip_state = paneless_state(st)
    paneless_report = []

    decisions = []
    for b in sorted(targets):
        last = st["last"].get(b)
        try:
            rows, top = scan_board(targets[b], last if last is not None else (1 << 62))
        except sqlite3.Error as e:
            # Unreadable board: warn once (per board per run) and keep going —
            # one broken board must never stall the other 25.
            if b not in warned:
                warned.add(b)
                LOG.warning("orch-waker %s: unreadable (%s) — skipping", b, e)
            continue
        if last is None:  # first sight of this board: tail start, no backlog flood
            st["last"][b] = top
            continue
        for ev in rows:
            st["last"][b] = max(st["last"][b], ev[0])
            line = describe(ev)
            if line is not None:
                # The identity rides with the line (t_ff520296): without it the
                # batch is just prose and the waker can never tell whether THIS
                # event was already delivered by the other emitter.
                st["pending"].setdefault(b, []).append([now, line, event_identity(ev)])

        target = has_orch(b) if has_orch is not None else True
        if b in paused or not target:
            st["pending"].pop(b, None)
            continue
        pend = _clean_pending(st["pending"].get(b))
        # ── one event, one orchestrator wake (t_ff520296) ──────────────────
        # The gateway kanban notifier delivers its own wake for the very same
        # task_events row. Before deciding to speak, drop from this batch every
        # event its own subscription cursor says it already claimed for THIS
        # orchestrator profile. Dropped BEFORE the debounce math on purpose: a
        # line nobody needs must not hold the batch open and delay a line
        # somebody does. The drop is persisted either way below, so a suppressed
        # event is never re-examined (and never re-logged) on a later tick.
        pend, gone = _suppress_gateway_delivered(
            pend, targets[b],
            target if isinstance(target, str) and target else orch_name(b),
            wake_ledger)
        for ident in gone:
            LOG.info("orch-waker %s: %s/%s event id=%s already delivered by the "
                     "gateway notifier — wake suppressed",
                     b, ident[0], ident[1], ident[3])
        suppressed.extend({"board": b, "task": i[0], "kind": i[1],
                           "event_id": i[3], "event_at": i[2]} for i in gone)
        # ── the shared wake-once claim: same moment, same reason ─────────
        # (t_2cd692f0, hermes-agent#152206 §3.1). The cursor above can only
        # report what the notifier CONSUMED; this table is what either emitter
        # OWES or DELIVERED, keyed by the same event id. Read-only here — the
        # claim itself is taken below, only on the tick that sends — and dropped
        # before the debounce math for the same reason as the ledger: a line
        # nobody owes must not hold the batch open and delay a line somebody
        # does. Non-wake-bearing kinds (spawn_failed first among equals) are not
        # even asked about, so they can never be suppressed by a claim.
        orch_profile = (target if isinstance(target, str) and target
                        else orch_name(b))
        pend, gone = _suppress_claimed(pend, targets[b], orch_profile, wake_claim)
        for ident in gone:
            LOG.info("orch-waker %s: %s/%s event id=%s wake already claimed by "
                     "another emitter — wake suppressed",
                     b, ident[0], ident[1], ident[3])
        suppressed.extend({"board": b, "task": i[0], "kind": i[1],
                           "event_id": i[3], "event_at": i[2]} for i in gone)
        if not pend:
            st["pending"].pop(b, None)
            continue
        st["pending"][b] = pend
        # Dead-pane backoff (t_f1122b7a, FIX 2). An armed window skips the
        # delivery — and because nothing is attempted, nothing is audited: the
        # audit file is the operator's evidence trail, not a 30 s spool of the
        # same failure. The batch stays in `pending`, so when the window
        # expires the whole accumulated set goes out as ONE nudge.
        ent = fails.get(b)
        # Only an ARMED counter (n reached the threshold) can skip a board; a
        # board still below it keeps accumulating across ticks (that is the
        # pre-existing retry path, and popping its counter here would mean the
        # threshold could never be reached at all).
        if ent and ent["n"] >= fail_threshold:
            left = backoff_seconds_left(ent, now, backoff_s, fail_threshold)
            if left > 0:
                backoff_report.append({"board": b, "retry_in_s": round(left, 1),
                                       "failures": ent["n"]})
                continue
            # Window expired: retire the counter, so the board gets a fresh set
            # of `fail_threshold` attempts and `n` always means "consecutive
            # failures since the last window".
            fails.pop(b, None)
        if now - pend[0][0] < debounce_s or now - st["sent"].get(b, 0) < min_gap_s:
            continue
        if inject is None:
            # Report-only pass (the W1 default): the decision is returned and
            # `pending` is kept — and NOTHING is claimed. A claim taken on a
            # tick that cannot send would hold the lease and mute the gateway
            # notifier for `lease_s` for a wake nobody ever sent, which is a
            # dropped wake dressed as a dedupe.
            decisions.append(dict(
                {"board": b, "msg": build_message(b, pend),
                 "lines": list(dict.fromkeys(p[1] for p in pend))}, ok=None))
            continue
        # ── the persistent no-pane PARK (t_a5970748) ──────────────────────
        # A board parked by the failure branch (below, at the send) re-checks
        # here for every future batch. The retry clock is GONE — nothing on a
        # timer releases a park; only positive evidence does. Two exits: the
        # resolved target is no longer the parked one (an ``orch_map`` remap
        # clears a stale verdict immediately — the same operator edit that
        # resets the failure counters, and the answer to the 2,203-line
        # orchpad storm), or a fresh sweep SEES a pane for the parked profile.
        # Still absent, or blind (unknown): stay parked — a sweep that cannot
        # see cannot release anything, and a re-attempt resolves nothing an
        # attempt just failed to resolve. Placement matches the
        # pane-expectation gate below it: after every delivery gate, before
        # the claim is taken, so a board that will not speak claims nothing.
        parked = skip_state.get(b)
        if parked and parked.get("reason") == REASON_NO_PANE_PERSISTENT:
            if parked.get("profile") != orch_profile:
                LOG.info("orch-waker %s: park was recorded for target %r but "
                         "the resolved target is now %r — park released",
                         b, parked.get("profile"), orch_profile)
                skip_state.pop(b, None)
            else:
                seen = _probe_pane(b, orch_profile, no_pane)
                if seen is False:
                    LOG.info("orch-waker %s -> %s: a pane is back — park "
                             "released, the next matured batch delivers",
                             b, orch_profile)
                    skip_state.pop(b, None)
                else:
                    # Announce-windowing, verbatim from the pane-expectation
                    # gate: ONE LOG line per backoff_s window, `n` still
                    # counts every batch it covered, so `status` can tell a
                    # board parked for a week from one parked this minute.
                    announce = (now - float(parked.get("at", now))
                                >= backoff_s)
                    n = int(parked.get("n", 0)) + 1
                    at = now if announce else float(parked.get("at", now))
                    skip_state[b] = {"at": at, "n": n, "profile": orch_profile,
                                     "reason": REASON_NO_PANE_PERSISTENT}
                    if announce:
                        LOG.warning("orch-waker %s -> %s: still no pane "
                                    "(parked, %d batch(es) covered) — %d "
                                    "pending line(s) advanced, no retry",
                                    b, orch_profile, n, len(pend))
                    st["pending"].pop(b, None)
                    paneless_report.append(
                        {"board": b, "profile": orch_profile,
                         "reason": REASON_NO_PANE_PERSISTENT,
                         "ticks": n, "since": at})
                    continue
        # ── the pane-expectation gate (t_7b2d3dba) ────────────────────────
        # Everything above says "this board owes a nudge and it is due". This
        # asks the one remaining question — could it LAND? A target with
        # CONFIRMED zero panes that hscc has retired is one that can never
        # answer: that is exactly the state ``general`` reached (138
        # byte-identical ``no_panes`` audit lines, batch never draining), and it
        # happened because ``resolve_orch`` approves ``<board>-orch`` on
        # directory existence alone, while ``main_orch`` documents that the
        # retired cluster-wide identity is deliberately left on disk.
        #
        # Placement IS the contract: after every delivery gate (paused, dedupe,
        # dead-pane backoff, debounce, min-gap, inject-wired) and BEFORE the wake
        # claim is taken. A claim held by a waker that will not speak mutes the
        # gateway notifier for ``lease_s`` — the dropped-wake-dressed-as-dedupe
        # this module already refuses elsewhere — so this path writes nothing at
        # all: no board read, no audit line, no claim, no decision. The ONLY
        # effect is the drain, plus one log line per ``backoff_s`` window and the
        # per-tick entry the stream stamp publishes.
        reason = paneless(b, target) if paneless is not None else None
        if reason:
            prev = skip_state.get(b) or {}
            # `at` is when the skip was last ANNOUNCED, not when it started: the
            # window keeps the LOG line off the 30 s metronome while `n` still
            # counts every tick it covered, so `status` can tell a board that has
            # been inert for a day from one that went inert this minute.
            announce = (not prev) or (now - float(prev.get("at", now)) >= backoff_s)
            n = int(prev.get("n", 0)) + 1
            at = now if announce else float(prev.get("at", now))
            skip_state[b] = {"at": at, "n": n, "profile": str(target),
                             "reason": str(reason)}
            if reason == REASON_FRESH_GRACE:
                # FIRST-RUN GRACE (FIX W2-4, t_fa5c6ab5) — the ONE skip that
                # keeps the batch. A never-paned fresh <board>-orch is not a
                # retired identity: a pane IS expected, the operator just has
                # not opened it yet. Draining would DROP wakes that become
                # deliverable the moment that pane exists, so the batch stays
                # in `pending` exactly as on the dead-pane retry path — and
                # nothing is attempted: no inject, no audit line, no wake
                # claim, no failure-count tick. Bounded twice over: a pane
                # appearing ends it, and so does the directory ageing past the
                # grace window, after which normal retry owns the board.
                if announce:
                    LOG.warning("orch-waker %s -> %s: fresh orch, no pane yet "
                                "(%s) — nudge deferred, %d pending line(s) kept "
                                "(no audit line, no wake claim)",
                                b, target, reason, len(pend))
                paneless_report.append({"board": b, "profile": str(target),
                                        "reason": str(reason), "ticks": n,
                                        "since": at})
                continue
            if announce:
                LOG.warning("orch-waker %s -> %s: no pane and none expected (%s) "
                            "— nudge skipped, %d pending line(s) drained "
                            "(no audit line, no wake claim)",
                            b, target, reason, len(pend))
            # The drain is what "pending never accumulates" MEANS: the watermark
            # in st["last"] already advanced above, so these exact events are
            # never re-examined — and because the verdict is re-evaluated every
            # tick, the moment a real pane appears the NEXT event nudges normally
            # (with no flood of the drained history, which is the point).
            st["pending"].pop(b, None)
            paneless_report.append({"board": b, "profile": str(target),
                                    "reason": str(reason), "ticks": n,
                                    "since": at})
            continue
        # ── take the claim, immediately before the keystroke ──────────────
        # After EVERY gate (debounce, min-gap, dead-pane backoff) and before
        # `inject`, so a claim is only ever held by a waker that is about to
        # speak. What comes back un-held is an event the other emitter holds or
        # has already delivered: it goes out of THIS batch, and the batch is
        # rebuilt without it so the nudge never mentions a card the
        # orchestrator was already woken for.
        pend, gone = _claim_take(pend, targets[b], orch_profile, wake_claim)
        for ident in gone:
            LOG.info("orch-waker %s: %s/%s event id=%s wake claimed by the "
                     "other emitter at send time — wake suppressed",
                     b, ident[0], ident[1], ident[3])
        suppressed.extend({"board": b, "task": i[0], "kind": i[1],
                           "event_id": i[3], "event_at": i[2]} for i in gone)
        if not pend:
            st["pending"].pop(b, None)
            continue
        st["pending"][b] = pend
        owed = _wake_claim_asked(pend)          # what this send must settle
        msg = build_message(b, pend)
        decision = {"board": b, "msg": msg,
                    "lines": list(dict.fromkeys(p[1] for p in pend))}
        try:
            ok = bool(inject(b, msg))
        except Exception as e:  # noqa: BLE001 — a waker never crashes on delivery
            ok = False
            LOG.warning("orch-waker %s: inject raised: %s", b, e)
        # ── settle the claim the way the send went (t_2cd692f0) ───────────
        # ok=True  -> confirm: the orchestrator took (or queued) the turn; the
        #             row becomes the receipt that suppresses the other emitter.
        # ok=False -> WakeNotAccepted: the row must GO, not sit there pretending
        #             a refused keystroke was a delivery. An unconfirmed lease
        #             left behind mutes the gateway notifier for `lease_s` for a
        #             wake that never happened — and holder-only release means
        #             this only ever deletes a row this waker itself took.
        # Best-effort both ways: the send already happened, so a claim layer
        # that is down must never turn a delivered wake into a failed one.
        if owed:
            try:
                (wake_claim.confirm if ok else wake_claim.release)(
                    targets[b], orch_profile, owed)
            except Exception as e:  # noqa: BLE001 — the send is already done
                LOG.warning("orch-waker %s: wake claim not settled after a %s "
                            "send (%s) — the lease expires on its own",
                            b, "accepted" if ok else "refused", e)
        decision["ok"] = ok
        if ok:
            st["sent"][b] = now
            st["pending"].pop(b, None)
            fails.pop(b, None)      # a delivery clears the board's counter
            # A delivered nudge is PROOF the pane is there: the skip record goes
            # with it, so if the board ever goes pane-less again it announces on
            # its own first skip instead of hiding behind a stale window.
            skip_state.pop(b, None)
        else:
            n = (fails.get(b) or {}).get("n", 0) + 1
            fails[b] = {"n": n, "at": now}
            # ── the terminal test (t_a5970748) ────────────────────────────
            # The moment a persistence threshold has been crossed is the one
            # moment worth asking whether the target has a pane AT ALL — one
            # probe, memoised per tick like every other pane read. A
            # CONFIRMED zero turns this board from "back off and retry
            # forever" into PARKED: ONE alarm, the batch advances, the retry
            # clock never re-arms. A pane that is PRESENT, or a sweep that
            # cannot tell, keeps the t_f1122b7a windowed-retry path verbatim:
            # an operator's own pane, briefly gone, must still get its batch.
            absent = None
            if n >= fail_threshold:
                absent = _probe_pane(b, orch_profile, no_pane)
            if absent is True:
                st["pending"].pop(b, None)   # advance: the watermark already
                # passed these events — they are never re-examined, re-audited
                # or re-sent. Re-sending them per 30 s is the exact 2,203-line
                # storm this rule deletes.
                fails.pop(b, None)           # no window to honour — a
                # timer-retry against a confirmed-dead target is the
                # anti-pattern, not the fix.
                skip_state[b] = {"at": now, "n": 1, "profile": orch_profile,
                                 "reason": REASON_NO_PANE_PERSISTENT}
                LOG.warning("orch-waker %s -> %s: %d consecutive delivery "
                            "failures and a CONFIRMED zero-pane sweep — "
                            "PARKED: %d pending line(s) advanced, no further "
                            "retries until a pane is SEEN or the owner is "
                            "remapped (an orch_map edit releases on its very "
                            "next tick)",
                            b, orch_profile, n, len(pend))
                paneless_report.append(
                    {"board": b, "profile": orch_profile,
                     "reason": REASON_NO_PANE_PERSISTENT,
                     "ticks": 1, "since": now})
            else:
                LOG.warning("orch-waker %s: delivery FAILED — pending kept "
                            "for retry", b)
                if n >= fail_threshold:
                    # ONE line per armed window (the window itself suppresses the
                    # per-tick retry warnings) — the operator's signal that this
                    # board's orchestrator pane is not there.
                    LOG.warning("orch-waker %s: %d consecutive delivery "
                                "failures — backing off %ss (pending kept, "
                                "no audit lines)", b, n, backoff_s)
        decisions.append(decision)

    if fails:
        st[FAIL_STATE_KEY] = fails
    else:
        st.pop(FAIL_STATE_KEY, None)
    # Written ONLY while non-empty, so a board nobody is skipping leaves the
    # state document exactly the stopgap's three keys (the W1 takeover promise
    # that `test_state_file_is_exactly_the_stopgap_schema` pins).
    if skip_state:
        st[PANELESS_STATE_KEY] = skip_state
    else:
        st.pop(PANELESS_STATE_KEY, None)
    # The map fingerprint is persisted only when a map is actually configured,
    # so the default (no map) state document stays the stopgap's three keys.
    if isinstance(orch_map, dict) and orch_map:
        st[MAP_STATE_KEY] = now_fp
    else:
        st.pop(MAP_STATE_KEY, None)
    if backoff_report and report is not None:
        report["backoff"] = backoff_report
    if paneless_report and report is not None:
        # Fail-LOUD, the same rule as `suppressed` above: a waker that stops
        # nudging a board forever is indistinguishable from a healthy quiet one
        # unless the fact leaves the module. The daemon stamps it on the stream
        # and the stream message names it, so `hscc verify`/`hscc doctor` see a
        # board being skipped rather than a `steady` that hides it.
        report["paneless"] = paneless_report
    if suppressed and report is not None:
        # Fail-LOUD, the t_fa9a2faf rule: a dedupe that swallowed EVERY event
        # would look exactly like a healthy quiet board in the logs, so the
        # count leaves the module on the same channel the backoff uses and the
        # daemon stamps it on the stream where doctor/verify can see it.
        report["suppressed"] = suppressed
    save_state(st, state_path)
    return decisions


# =========================================================================== #
# W2 — the real seams: orch resolution, paused read, repl_inject delivery,
# JSONL audit, and the ``run_tick`` entry the daemon loop (W3) calls.
#
# ``tick`` above stays pure (injected seams only). Everything BELOW the line
# is the wiring: it reads the two stopgap rule-files, resolves the
# ``<board>-orch`` profile on disk, and delivers through the in-process
# ``repl_inject`` parity module (t_ff665ff9, hscc-api/repl_inject.py) — the
# same entry point ``orch_message`` (t_a15f3047) and the flightdeck CLI
# (hscc-project/flightdeck/core/repl_delivery.py) use. NEVER a shell-out to
# ~/bin/hermes-inject, NEVER raw tmux from here: pane discovery, the
# exactly-one-pane rule and the busy→/queue mode decision all belong to
# repl_inject and are inherited, not reimplemented.
# =========================================================================== #

#: JSONL audit log — one line per delivery ATTEMPT, append-only.
DEFAULT_AUDIT_PATH = "~/.hscc/state/orch_waker.jsonl"
#: Paused-board file (the ``hscc kanban pause`` state; keys are board slugs).
DEFAULT_PAUSED_PATH = "~/.hscc/state/kanban_paused.json"
#: How much of the failure text the audit ``outcome`` keeps (stopgap log tail).
ERROR_TAIL = 200
#: Longest nudge text kept in the audit ``msg`` (stopgap logged msg[:300]).
AUDIT_MSG_MAX = 300


def orch_name(board: str) -> str:
    """Board -> orchestrator profile NAME by convention (no disk check).

    Reuses the repo's single naming rule — ``kanban_pause.orchestrator_for``
    (``<board>-orch``), the same convention ``kanban_live`` renders and
    ``hscc kanban pause`` steers. If that helper is somehow unavailable the
    rule is reproduced verbatim, so the fallback cannot drift from it.
    """
    try:
        from . import kanban_pause
        return kanban_pause.orchestrator_for(board)
    except Exception:  # pragma: no cover — same-package import, defensive only
        return f"{board}-orch"


def profile_exists(name: str, profiles_dir=None, hermes_home=None) -> bool:
    """Is ``name`` a real profile directory on disk?

    The same existence rule :func:`resolve_orch` has always used for the
    ``<board>-orch`` convention, extracted so the configured ``orch_map``
    (t_f1122b7a) can be checked by exactly the same test — a map entry naming a
    profile that does not exist must fall back, not go dark.
    """
    home = _resolve(hermes_home or DEFAULT_HERMES_HOME)
    pdir = _resolve(profiles_dir) if profiles_dir else os.path.join(home, "profiles")
    return bool(name) and os.path.isdir(os.path.join(pdir, str(name)))


def mapped_orch(board: str, orch_map, profiles_dir=None,
                hermes_home=None) -> str | None:
    """The operator's configured profile for ``board``, if there is a usable one.

    Returns the mapped name only when the config maps this board AND that
    profile exists on disk. A map entry pointing at a profile that is NOT there
    deliberately does NOT suppress the board: it falls through to the
    ``<board>-orch`` convention, because the operator's typo in a map value must
    not be able to silence a board that the convention would have reached.
    """
    if not isinstance(orch_map, dict):
        return None
    name = orch_map.get(board)
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    return name if profile_exists(name, profiles_dir, hermes_home) else None


def resolve_orch(board: str, profiles_dir=None, hermes_home=None,
                 orch_map=None):
    """Board -> orchestrator profile name, or None when there is no target.

    Resolution order (t_f1122b7a): the configured ``orch_map`` entry first — when
    it exists and names a profile that exists on disk — then the
    ``~/.hermes/profiles/<board>-orch`` existence rule the stopgap used
    (``profiles_dir``/``hermes_home`` relocate it for tests). No hardcoded board
    list anywhere: a board the operator has not mapped and that has no
    ``<board>-orch`` profile is never nudged and never audited, because there is
    no REPL to reach.
    """
    mapped = mapped_orch(board, orch_map, profiles_dir, hermes_home)
    if mapped:
        return mapped
    name = orch_name(board)
    return name if profile_exists(name, profiles_dir, hermes_home) else None


#: Verbatim copy of ``main_orch.RETIRED_MARKER``, used ONLY when the resolver
#: itself cannot be imported (see :func:`_retired_marker`). Same posture as
#: :func:`orch_name`'s fallback: the rule is reproduced exactly so the fallback
#: cannot drift, and it is a fallback — the resolver stays the source of truth.
_RETIRED_MARKER_FALLBACK = "retired \u2014 use"


def _load_main_orch():
    """Import ``hscc-roles/main_orch.py`` (the one identity resolver), or None.

    The sibling-dir rule is the one ``load_repl_inject`` uses for ``hscc-api``
    and ``main_cli``/``main_wakeups`` use for this same module: ``hscc-roles``
    sits beside ``hscc_daemon`` in the repo AND in the deployed
    ``~/.hermes/plugins`` layout, so one rule covers both.

    Unlike those two callers this loader NEVER raises and never returns a
    half-resolved module: the waker only *reads* an identity here (it never
    launches a pane with it), so a missing resolver must degrade to "cannot
    tell" — which :func:`paneless_reason` turns into "keep nudging", never into
    a skipped board and never into an exception in the middle of a tick. The
    ``sys.path`` entry is removed again on failure, as in ``load_repl_inject``.
    """
    try:
        import main_orch  # noqa: F401  (already importable)
        return main_orch
    except ImportError:
        pass
    roles_dir = str(Path(__file__).resolve().parent.parent / "hscc-roles")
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


def _retired_marker() -> str:
    """hscc's retirement marker — the string the migration writes and greps."""
    mod = _load_main_orch()
    marker = getattr(mod, "RETIRED_MARKER", None) if mod is not None else None
    return marker if isinstance(marker, str) and marker else _RETIRED_MARKER_FALLBACK


def profile_is_retired(name: str, profiles_dir=None, hermes_home=None) -> bool:
    """Did hscc's OWN migration retire this profile in place?

    ``resolve_orch`` can only test that a profile DIRECTORY exists, and
    :mod:`hscc-roles.main_orch` documents that a retired cluster-wide identity is
    deliberately LEFT on disk — the resolver's own docstring says the legacy
    catch-all profile stays "on disk (retired, never deleted)". Directory
    existence is therefore not evidence that anyone is home; the retirement block
    written into the profile's ``SOUL.md`` is, and it is written by hscc itself.

    Read exactly the way ``migrate_main`` reads it — the marker against
    CASEFOLDED text — so the waker and the migration can never disagree about
    what "retired" means. Never raises: a missing or unreadable ``SOUL.md`` is
    NOT a retirement (unknown keeps the board nudging), because this answer is
    only ever allowed to *remove* a delivery.
    """
    if not name:
        return False
    home = _resolve(hermes_home or DEFAULT_HERMES_HOME)
    pdir = _resolve(profiles_dir) if profiles_dir else os.path.join(home, "profiles")
    soul = os.path.join(pdir, str(name), "SOUL.md")
    try:
        with open(soul, encoding="utf-8", errors="replace") as fh:
            text = fh.read(RETIREMENT_SCAN_MAX)
    except OSError:
        return False
    return _retired_marker() in text.casefold()


def legacy_cluster_identity(profile: str, board: str, hscc_dir=None) -> bool:
    """Is ``profile`` the retired cluster-wide identity of the board ``board``?

    The second, identity-shaped half of "no pane is expected": the main
    orchestrator's board is served by ``main_orch.main_profile()`` (default
    ``general``), and the cluster-wide identities that design REPLACED — the
    resolver's legacy catch-all profile (``main_orch.legacy_general_profile()``)
    and its legacy role (``main_orch.LEGACY_ORCHESTRATOR_ROLE``) — are kept on
    disk but are never panned and never dispatched. A board that resolves to
    one of those (because the profile directory still exists, and
    ``resolve_orch`` stops at existence) has no pane to nudge and never will
    have one.

    The names are never spelled here — the resolver owns them, per its own
    docstring ("A function, not a bare constant reference, so modules that
    migrate the legacy profile never spell the old name into new code"). A
    missing resolver or an unreadable main-orchestrator document answers False:
    unknown never skips.
    """
    if not profile or not board:
        return False
    mod = _load_main_orch()
    if mod is None:
        return False
    try:
        legacy = {str(mod.legacy_general_profile()),
                  str(mod.LEGACY_ORCHESTRATOR_ROLE)}
        main_board = str(mod.main_board(hscc_dir))
    except Exception as e:  # noqa: BLE001 — unknown never skips a board
        LOG.debug("orch-waker: main-orchestrator identity unreadable (%s)", e)
        return False
    return str(profile) in legacy and str(board) == main_board


def profile_age_seconds(name: str, profiles_dir=None, hermes_home=None,
                        now=None, _stat=None):
    """Seconds since this profile DIRECTORY came into existence, or None.

    The "fresh orch" evidence for the first-run grace (FIX W2-4,
    t_fa5c6ab5): ``hscc project new`` provisions ``<name>-orch`` by CREATING
    the profile directory, so the directory's creation time IS the
    provisioning time — the fact the waker needs, read from the same
    ``profiles_dir`` layout :func:`profile_is_retired` uses.

    macOS records creation as ``st_birthtime``; where that field is absent
    ``st_mtime`` is the best-available proxy, and it errs long (a directory
    still gaining files reads younger than it is) — a LONGER grace is the
    safe direction, because grace only ever defers, never drains.

    Never raises: a missing or unreadable directory answers None, and None
    is UNKNOWN — unknown never skips, the standing posture of this module.
    ``_stat`` is the seam tests use to hand back a born directory of any
    age (``os.utime`` cannot backdate a birthtime, so without the seam the
    grace-expiry path would be untestable on macOS).
    """
    if not name:
        return None
    home = _resolve(hermes_home or DEFAULT_HERMES_HOME)
    pdir = (_resolve(profiles_dir) if profiles_dir
            else os.path.join(home, "profiles"))
    path = os.path.join(pdir, str(name))
    try:
        st = (_stat or os.stat)(path)
    except OSError:
        return None
    born = getattr(st, "st_birthtime", None)
    if born is None:
        born = getattr(st, "st_mtime", None)
    if born is None:  # pragma: no cover — a stat_result always has mtime
        return None
    return max(0.0, (_real_time() if now is None else float(now)) - float(born))


def make_paneless_checker(profiles_dir=None, hermes_home=None, repl=None,
                          hscc_dir=None, fresh_grace_s=DEFAULT_FRESH_GRACE_S,
                          now=None, _profile_age=None):
    """Build the ``tick(paneless=...)`` seam: ``(board, profile) -> reason|None``.

    The wiring half of :func:`paneless_reason`. Cost discipline matters — this
    runs inside a 30 s daemon loop over every board:

      * the pane sweep happens ONCE per checker instance, and ``run_tick``
        builds one instance per tick, so the tmux budget is one
        ``hermes_panes()`` per scan pass, never one per board;
      * the sweep is asked lazily, and the core only asks when a batch has
        already cleared every other delivery gate — a quiet board pays nothing;
      * a profile's ``SOUL.md`` is read only once the sweep has CONFIRMED no
        pane for it, and the answer is cached per instance, so healthy boards
        never touch a profile file at all;
      * the identity answer is cached per ``(board, profile)`` — the pair the
        verdict is about. A board-keyed cache would let one profile borrow
        another's "this is the retired cluster identity" answer, which silences
        a lane that was never retired (pinned by
        ``test_the_identity_verdict_never_leaks_between_profiles_of_one_board``);
      * the FRESH-ORCH age (FIX W2-4) costs one ``stat`` per profile, asked
        only after the sweep confirmed zero panes AND no retirement record
        said no-pane-is-expected — i.e. only for exactly the boards the old
        code would have retried forever.

    Blindness is sticky and never skips: no ``repl`` module, or a sweep that
    raised (no socket, or the ambiguous two-servers refusal ``repl_inject``
    refuses to guess between) means "unknown", and unknown keeps the existing
    retry path — the same fail-open posture as every other read in this
    module. An unreadable profile DIRECTORY answers the same way via
    :func:`profile_age_seconds` returning None.
    """
    cache: dict = {"panes": None, "blind": None}
    retired_cache: dict = {}
    age_cache: dict = {}
    age_fn = _profile_age or profile_age_seconds
    #: Keyed by the PAIR this seam answers for. ``check(board, profile)`` is
    #: public (``tick(paneless=...)``) and ``legacy_cluster_identity`` reads BOTH
    #: halves, so a board-keyed cache would hand a second profile of the same
    #: board the first profile's identity verdict — i.e. SKIP a live lane because
    #: some other name on that board is the retired cluster identity, and
    #: attribute the skip to a retirement record that is not about it.
    legacy_cache: dict = {}

    def _panes_by_profile():
        if cache["panes"] is not None or cache["blind"] is not None:
            return cache["panes"], cache["blind"]
        module = repl if repl is not None else load_repl_inject()
        if module is None:
            cache["blind"] = "repl_inject not importable"
            LOG.info("orch-waker: pane discovery unavailable (%s) — every board "
                     "stays nudgeable", cache["blind"])
        else:
            try:
                panes = module.hermes_panes() or []
            except Exception as e:  # noqa: BLE001 — unknown, never "zero panes"
                cache["blind"] = f"pane discovery: {type(e).__name__}: {e}"
                LOG.info("orch-waker: pane discovery failed (%s) — every board "
                         "stays nudgeable", cache["blind"])
            else:
                counts: dict = {}
                for p in panes:
                    prof = str((p or {}).get("profile") or "")
                    counts[prof] = counts.get(prof, 0) + 1
                cache["panes"] = counts
        return cache["panes"], cache["blind"]

    def check(board, profile):
        if not profile:
            return None
        panes, blind = _panes_by_profile()
        if blind:
            return None
        count = int(panes.get(str(profile), 0))
        if count:
            return None                      # (A) fails: there IS a pane
        name = str(profile)
        retired = retired_cache.get(name)
        if retired is None:
            retired = retired_cache[name] = profile_is_retired(
                name, profiles_dir, hermes_home)
        if not retired:
            key = (str(board), name)
            if key not in legacy_cache:
                legacy_cache[key] = legacy_cluster_identity(name, board, hscc_dir)
            if not legacy_cache[key]:
                # No retirement record — but a NEVER-PANED FRESH ORCH is the
                # third, transient evidence (FIX W2-4, t_fa5c6ab5): zero panes
                # AND a profile directory created inside the grace window.
                # tick DEFERS on this reason (keeps the batch); it never
                # drains. An unreadable directory answers None = unknown =
                # no skip.
                if name not in age_cache:
                    age_cache[name] = age_fn(name, profiles_dir, hermes_home,
                                             now=now)
                age = age_cache[name]
                fresh = (age is not None and fresh_grace_s > 0
                         and age < float(fresh_grace_s))
                return paneless_reason(count, fresh_grace=fresh)
        return paneless_reason(count, retired=retired,
                               legacy_identity=not retired)

    def probe(profile):
        """The RAW absence fact for the terminal rule (t_a5970748), no
        expectation half: ``True`` = a sweep that SUCCEEDED counted zero
        panes for this profile, ``False`` = it counted at least one,
        ``None`` = blind. Reads the SAME memoised sweep as ``check``, so the
        per-tick tmux budget stays ONE ``hermes_panes()`` for both seams.
        """
        if not profile:
            return None
        panes, blind = _panes_by_profile()
        if blind:
            return None
        return int(panes.get(str(profile), 0)) == 0

    # Dynamic attribute (invisible to static checkers, read at the wiring
    # via getattr(..., "probe", None) — an absent attribute means
    # "no probe", which is exactly the pre-t_a5970748 behaviour).
    setattr(check, "probe", probe)
    return check


def read_paused(paused_path=None) -> set:
    """Paused board slugs from the ``hscc kanban pause`` state file.

    The stopgap rule (file keys = paused boards), but read through
    ``kanban_pause`` so the ``_``-prefixed bookkeeping keys the pause tool
    stores alongside boards (e.g. its saved ``auto_decompose`` value) are
    filtered exactly the way the pause tool filters them. A missing or
    unreadable file means nothing is paused — the waker never dies on it.
    """
    try:
        from . import kanban_pause
        state = kanban_pause.load_state(_resolve(paused_path or DEFAULT_PAUSED_PATH))
    except Exception as e:  # noqa: BLE001 — a waker never dies reading a rule file
        LOG.warning("orch-waker: paused file unreadable (%s) — treating as none", e)
        return set()
    return set(kanban_pause.paused_boards(state))


def load_repl_inject():
    """Import the in-process ``repl_inject`` parity module, or None.

    Same sibling-dir loader as ``api_cli._load_api_server`` /
    ``orch_message._load_repl_inject`` / ``repl_delivery._repl_inject``: the
    ``hscc-api`` dir sits beside ``hscc_daemon`` in the repo AND in the
    deployed ``~/.hermes/plugins`` layout, so one rule covers both. On a
    failed import the sys.path entry is removed again (a missing sibling
    must not leave the process with a polluted path).
    """
    try:
        import repl_inject  # noqa: F401  (already importable)
        return repl_inject
    except ImportError:
        pass
    api_dir = str(Path(__file__).resolve().parent.parent / "hscc-api")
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


def append_audit(entry: dict, audit_path=None) -> bool:
    """Append one JSONL audit line. True on success, False on failure.

    One line per attempt, never rewritten — the file is the operator's
    evidence trail (same posture as orch_message's audit log). A failure to
    write is logged but never raises: losing the audit line must never stop
    the waker mid-tick and must never lose a delivery attempt that already
    happened.
    """
    path = _resolve(audit_path or DEFAULT_AUDIT_PATH)
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    except OSError as e:
        LOG.warning("orch-waker: cannot append audit line to %s (%s)", path, e)
        return False


def _outcome_text(exc) -> str:
    """Audit ``outcome`` tail for a failed attempt (bounded, one line)."""
    text = " ".join(str(exc or "delivery error").split())
    return f"failed: {text[-ERROR_TAIL:]}"


def make_inject(repl=None, mode="auto", profiles_dir=None, hermes_home=None,
                audit_path=None, clock=None, orch_map=None):
    """Build the ``tick(inject=...)`` callable that delivers for real.

    ``(board, msg) -> bool``: resolves the board's orch profile (configured
    ``orch_map`` first, then the ``<board>-orch`` convention — t_f1122b7a), hands
    the text to ``repl_inject.inject(profile, msg, mode="auto")`` — the parity
    module's mode logic sends ``/queue`` while the orch is busy and a plain
    message when idle, so a nudge never cuts off a running turn — and appends
    the audit line for the attempt either way. Exceptions (InjectError kinds
    included) become ``ok=False`` + a failed audit line; the core's
    pending-retry rule then redelivers on a later tick, auditing that attempt
    too — and the core's dead-pane backoff (t_f1122b7a) stops the retries once
    ``fail_threshold`` consecutive attempts to that board have failed.
    ``repl``/``clock``/paths are injectable so tests never touch tmux; ``mode``
    stays injectable but the built-in always uses ``auto``.
    """
    def inject(board, msg):
        profile = (resolve_orch(board, profiles_dir, hermes_home, orch_map)
                   or orch_name(board))
        module = repl if repl is not None else load_repl_inject()
        if module is None:
            ok, detail = False, _outcome_text(
                RuntimeError("repl_inject not importable (hscc-api plugin missing)"))
        else:
            try:
                module.inject(profile, msg, mode=mode)
                ok, detail = True, "sent"
            except Exception as e:  # noqa: BLE001 — InjectError kinds + any tmux fail
                ok, detail = False, _outcome_text(e)
        append_audit({
            "ts": round((clock or _real_time)(), 3),
            "board": board,
            "profile": profile,
            "ok": ok,
            "outcome": detail,
            "msg": (msg or "")[:AUDIT_MSG_MAX],
        }, audit_path)
        if not ok:
            LOG.warning("orch-waker %s -> %s: %s", board, profile, detail)
        return ok
    return inject


def _real_time() -> float:
    import time
    return time.time()


# =========================================================================== #
# W3 — operator config (``orch_waker.enabled`` + knobs) and the status read
# the CLI/doctor consume.
#
# Shape mirrors the daemon's other daemon-resident features exactly —
# autodown owns ``~/.hscc/autodown.json`` with a DEFAULT_CONFIG dict merged
# over what is on disk, api_cli owns ``~/.hscc/api.json``; the waker owns
# ``~/.hscc/orch_waker.json``. One flat JSON object, one loader, one writer,
# and the config re-read EVERY tick, so a mid-run ``hscc orch waker disable``
# takes effect on the next tick with no daemon restart (same hot-reload
# contract as ``_autodown_tick``). The card's dotted key names
# (``orch_waker.enabled``) are the FEATURE's namespace — the file itself is
# the namespace, exactly like autodown.json's own keys.
#
# ``enabled`` defaults ON, and that is the ONE deliberate difference from
# autodown, called out in the card, not an oversight: autodown fails CLOSED
# (absent/corrupt config => teardown never happens) because its action is
# destructive. The waker's action is a nudge into an idle REPL, the operator
# asked for it always-on, and a lost config file that silently stopped the
# waking is the exact failure the stopgap exists to prevent. So a missing
# file, a corrupt file, and a non-dict file all resolve to ENABLED.
# =========================================================================== #

#: The waker's config file. Written 0600 (the daemon's umask(0o077) owns the
#: whole ~/.hscc tree). Distinct from the waker's STATE file
#: (``state/orch_waker.json``) the way autodown.json is distinct from the
#: daemon's stream-state files: config is operator-owned (the CLI writes it),
#: state is daemon-owned (the tick writes it).
DEFAULT_CONFIG_PATH = "~/.hscc/orch_waker.json"

#: Defaults (W3): ON, and the stopgap's tuning verbatim. ``poll_s`` mirrors
#: ``POLL_S`` — the daemon's stream cadence and this knob are the same number
#: on purpose (see ``stream_interval``), and doctor derives its freshness
#: budget from HERE so the two cannot drift.
#:
#: t_f1122b7a adds the two dead-pane knobs and the profile override:
#:   ``orch_map``       — ``{board: profile}`` consulted by :func:`resolve_orch`
#:                        before the ``<board>-orch`` convention (the mapped
#:                        profile must exist on disk or the entry is ignored).
#:                        Default ``{}`` — no board is hardcoded in code; the
#:                        operator who has an orch running under a differently
#:                        named profile maps it in the config file himself.
#:   ``fail_threshold`` — consecutive failed attempts that arm the backoff.
#:   ``backoff_s``      — seconds the board stays skipped once armed.
#:   ``skip_boards``    — slugs the waker never nudges (a finished project whose
#:                        ``<board>-orch`` profile still exists but has no pane).
#:                        Treated exactly like a paused board, without pausing
#:                        its cards or holding ``auto_decompose`` fleet-wide.
CONFIG_DEFAULTS = {
    "enabled": True,      # default ON (W3 card) — see the fail-open note above
    "debounce_s": DEBOUNCE_S,
    "min_gap_s": MIN_GAP_S,
    "poll_s": POLL_S,
    "orch_map": {},
    "fail_threshold": DEFAULT_FAIL_THRESHOLD,
    "backoff_s": DEFAULT_BACKOFF_S,
    "skip_boards": [],
    # First-run grace for a never-paned fresh <board>-orch (FIX W2-4,
    # t_fa5c6ab5): seconds after profile-directory creation during which a
    # zero-pane board DEFERS (keeps the batch) instead of attempting retries.
    # 0 disables it — the pre-W2-4 retry-every-window behavior.
    "fresh_grace_s": DEFAULT_FRESH_GRACE_S,
}

#: Hard floors for the numeric knobs. Zero/negative would turn the debounce
#: into "nudge on every event" and the rate limit into "nudge every tick",
#: i.e. exactly the flood the batching rules exist to prevent. ``fail_threshold``
#: floors at 1 (0 would skip a board on its very first failure — a single
#: transient tmux hiccup must not cost the operator a backoff window);
#: ``backoff_s`` floors at the stream cadence, because a window shorter than a
#: tick cannot suppress a retry and would only hide the failure. The floor uses
#: ``POLL_S`` — the same number as ``daemon_ops.PERIODIC_INTERVALS``' cadence for
#: this stream (kept equal on purpose; see :func:`stream_cadence`).
_KNOB_FLOOR = {"debounce_s": 0, "min_gap_s": 0, "poll_s": 1,
               "fail_threshold": 1, "backoff_s": POLL_S,
               # 0 is a legitimate value here (grace OFF, the pre-W2-4
               # retry-every-window behavior); negatives clamp to 0 like this
               # floor already does for the other zero-floored knobs.
               "fresh_grace_s": 0}


def _coerce_knob(key, value):
    """A sane numeric value for ``key``, or the default.

    Booleans are rejected (``True`` is an ``int`` in Python; a bool in a
    seconds field is a typo, not a value). Non-finite values too — an
    ``Infinity`` rate limit would silence the board forever.
    """
    default = CONFIG_DEFAULTS[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return default
    if value < _KNOB_FLOOR[key]:
        return default
    return value


def _coerce_orch_map(value) -> dict:
    """A usable ``{board: profile}`` map, or ``{}``.

    Junk is dropped entry by entry — a non-string value, a blank value and a
    non-string key are all typos, and an entry that cannot be a profile name
    must never reach :func:`resolve_orch` (where a truthy value would win over
    the convention and route a board at a non-existent pane). A whole-value that
    is not an object at all degrades to the empty map, i.e. "no overrides", which
    is the default behaviour — never to a partial guess.
    """
    if not isinstance(value, dict):
        return {}
    out = {}
    for board, profile in value.items():
        if not isinstance(board, str) or not board.strip():
            continue
        if not isinstance(profile, str) or not profile.strip():
            LOG.warning("orch-waker: orch_map entry %r -> %r is not a profile "
                        "name — entry ignored", board, profile)
            continue
        out[board.strip()] = profile.strip()
    return out


def config_path(path=None) -> str:
    """Resolved path of the daemon operator config file (expanduser at call)."""
    return _resolve(path or DEFAULT_CONFIG_PATH)


def _coerce_skip_boards(value) -> list:
    """A sorted list of board slugs, or ``[]``; non-string entries dropped."""
    if not isinstance(value, (list, tuple)):
        return []
    return sorted({b.strip() for b in value if isinstance(b, str) and b.strip()})


def load_config(path=None) -> dict:
    """The waker's config file merged over defaults (always a COMPLETE dict).

    Absent file, unreadable file, invalid JSON and a non-object document all
    resolve to the defaults — i.e. ENABLED, at the stopgap's tuning (the
    fail-open rationale is in the header above). Only keys in
    ``CONFIG_DEFAULTS`` are returned, so a stray hand-edit cannot reach the
    tick, and a partial file (or one written by an older build) still yields
    every knob.

    ``orch_map`` is the one non-numeric knob and gets its own coercion
    (:func:`_coerce_orch_map`): a map is a *routing decision*, so junk in it is
    dropped entry by entry rather than trusted, and a junk whole-value falls
    back to the empty map. The returned dict always carries its OWN map dict, so
    a caller mutating its config cannot poison ``CONFIG_DEFAULTS`` for the next
    tick (the daemon re-reads the config every tick; a shared mutable default
    would be a slow leak with routing consequences).
    """
    cfg = dict(CONFIG_DEFAULTS)
    cfg["orch_map"] = {}
    cfg["skip_boards"] = []
    file = config_path(path)
    try:
        with open(file) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as e:
        LOG.warning("orch-waker: config %s unreadable (%s) — using defaults",
                    file, e)
        return cfg
    if not isinstance(doc, dict):
        LOG.warning("orch-waker: config %s is not an object — using defaults",
                    file)
        return cfg
    cfg["enabled"] = bool(doc.get("enabled", CONFIG_DEFAULTS["enabled"]))
    for key in ("debounce_s", "min_gap_s", "poll_s", "fail_threshold",
                "backoff_s"):
        cfg[key] = _coerce_knob(key, doc.get(key, CONFIG_DEFAULTS[key]))
    cfg["orch_map"] = _coerce_orch_map(doc.get("orch_map"))
    cfg["skip_boards"] = _coerce_skip_boards(doc.get("skip_boards"))
    return cfg


#: The state-document keys that carry PER-BOARD entries and belong to the
#: waker: the stopgap scan keys plus its failure and pane-less bookkeeping.
#: (``orch_map_fp`` is a whole-map fingerprint, not per-board, so it is NOT
#: one of these.) These are exactly the keys a retired board must be dropped
#: from — see :func:`drop_board_state`.
_PER_BOARD_STATE_KEYS = _STATE_KEYS + (FAIL_STATE_KEY, PANELESS_STATE_KEY)


def drop_board_state(board, state_path=None) -> str:
    """Drop ``board`` from the waker's per-board entries in the STATE file.

    The W2-5 purge's other half (t_6bd1b1b1 F2): the state document is keyed
    by board slug, so a retired board's ``fail``/``paneless``/``last``/
    ``pending``/``sent`` entries outlive the project, and a re-created board
    reusing the slug reads the RETIRED project's consecutive-failure counter
    on its first tick — at ``n >= fail_threshold`` its first delivery lands
    inside the dead project's backoff window and is silently skipped. The
    purge's own ``orch_map`` reasoning ("a stale entry would silently wake
    the retired project's profile") applies verbatim here.

    Write discipline is :func:`drop_orch_map_entry`'s, unchanged, because the
    state file is SHARED (the daemon's stream stamp and the stopgap keys live
    in it too): a missing file, an empty file, or a document with no entry
    for ``board`` is ``"nothing"`` and NEVER creates or rewrites anything (a
    purge must not stamp a state file that was not there); a non-object
    document raises (the caller reports the failed step); foreign keys and
    other boards' entries are carried through untouched, and only the
    :data:`_PER_BOARD_STATE_KEYS` dicts are ever edited. Returns
    ``"dropped"`` | ``"nothing"``.
    """
    file = _resolve(state_path or DEFAULT_STATE_PATH)
    if not os.path.exists(file):
        return "nothing"
    with open(file) as f:
        raw = f.read()
    if not raw.strip():
        return "nothing"
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError(f"{file} is not a JSON object — refusing to rewrite it")
    changed = False
    for key in _PER_BOARD_STATE_KEYS:
        ent = doc.get(key)
        if isinstance(ent, dict) and board in ent:
            ent = dict(ent)
            ent.pop(board)
            doc[key] = ent
            changed = True
    if not changed:
        return "nothing"
    parent = os.path.dirname(file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, file)
    return "dropped"


def drop_orch_map_entry(board, path=None, state_path=None) -> str:
    """Drop ``board`` from BOTH waker artefacts (the W2-5 purge step).

    ``project remove --purge`` calls this so a retired project cannot leave a
    routing entry behind: a stale ``orch_map`` entry outranks the
    ``<board>-orch`` convention in :func:`resolve_orch`, so a NEW board that
    reuses the slug would silently wake the retired project's profile. Since
    t_6bd1b1b1 F2 it clears the per-board state entries too
    (:func:`drop_board_state`) — the state document is keyed by the SAME slug,
    and leaving the retired project's failure counter behind puts a
    re-created board's first delivery inside a dead backoff window.

    ``path`` resolves the CONFIG (default :data:`DEFAULT_CONFIG_PATH`) and
    ``state_path`` the STATE document (default :data:`DEFAULT_STATE_PATH` —
    the two files are NOT siblings; production never writes a config-sibling
    state file, which is why the original repro could only green by clearing
    a prod-dead path). Each half keeps its own write discipline (absent
    file/entry -> never create or rewrite; non-object doc -> raise), each is
    attempted independently of the other's result, and the verdict is
    ``"dropped"`` when EITHER file was rewritten, else ``"nothing"``.
    """
    map_verdict = _drop_orch_map_config(board, path)
    state_verdict = drop_board_state(board, state_path)
    return ("dropped" if "dropped" in (map_verdict, state_verdict)
            else "nothing")


def _drop_orch_map_config(board, path=None) -> str:
    """Drop ``board`` from the waker's ``orch_map`` config document ONLY.

    Same write discipline as :func:`set_enabled` — the ONLY writers of this
    file are this function, ``set_enabled``, and the operator's own editor:
    a missing file or an absent entry is ``"nothing"`` and NEVER creates or
    rewrites the file (the purge must not stamp a config that was not there);
    a non-object document raises (the caller reports the failed step).
    Returns ``"dropped"`` | ``"nothing"``.
    """
    file = config_path(path)
    if not os.path.exists(file):
        return "nothing"
    with open(file) as f:
        raw = f.read()
    if not raw.strip():
        return "nothing"
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError(f"{file} is not a JSON object — refusing to rewrite it")
    orch_map = doc.get("orch_map")
    if not isinstance(orch_map, dict) or board not in orch_map:
        return "nothing"
    orch_map = dict(orch_map)
    orch_map.pop(board)
    doc["orch_map"] = orch_map
    parent = os.path.dirname(file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, file)
    return "dropped"


def set_enabled(enabled: bool, path=None) -> dict:
    """Flip ``enabled`` in the waker's config file. Returns the new block.

    The ONLY writer of this file besides the operator's own editor, and the
    CLI never rewrites it by hand — the daemon imports this same function, so
    a flip is visible to the tick on its very next pass with no restart and no
    second bookkeeping path to drift. Writes the COMPLETE schema (merged over
    ``CONFIG_DEFAULTS``), keeps any unrelated operator key that is already in
    the file, creates file/parents when missing, and swaps atomically (tmp +
    ``os.replace``) — the same discipline ``save_state`` and
    ``autodown.save_config`` use. Raises ``OSError`` on a failed read/write so
    the CLI reports a refusal instead of claiming a flip that did not happen,
    and refuses to clobber a document that is not a JSON object.
    """
    file = config_path(path)
    doc = {}
    if os.path.exists(file):
        with open(file) as f:
            raw = f.read()
        if raw.strip():
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(
                    f"{file} is not a JSON object — refusing to rewrite it")
            doc = loaded
    merged = dict(CONFIG_DEFAULTS)
    # `orch_map` is a mutable default: give the document its own dict so this
    # writer can never mutate CONFIG_DEFAULTS through it (t_f1122b7a knob).
    merged["orch_map"] = {}
    merged["skip_boards"] = []
    merged.update({k: v for k, v in doc.items() if k in CONFIG_DEFAULTS})
    merged["enabled"] = bool(enabled)
    doc.update(merged)
    parent = os.path.dirname(file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, file)
    return {k: doc[k] for k in CONFIG_DEFAULTS}


def stream_interval(cfg=None, path=None) -> int:
    """The configured ``poll_s``, clamped to a safe range.

    Bounded to ``[1, 3600]`` so a typo (``0`` => a hot loop; ``100000`` => a
    stream that never polls) cannot hurt. NOTE: this is the CONFIG value, not
    necessarily the scan cadence — the loop ticks the stream at
    ``PERIODIC_INTERVALS["orch_waker"]`` and the tick only POLLS at
    ``poll_s`` when that is LONGER than the stream cadence (a poll_s shorter
    than the cadence cannot make the waker scan faster than the loop wakes;
    see :func:`effective_scan_interval`).
    """
    cfg = cfg if cfg is not None else load_config(path)
    try:
        interval = int(cfg.get("poll_s", CONFIG_DEFAULTS["poll_s"]))
    except (TypeError, ValueError):
        interval = POLL_S
    return max(1, min(3600, interval or POLL_S))


#: Fallback for the stream cadence when ``daemon_ops`` cannot be consulted
#: (kept == its PERIODIC_INTERVALS entry; the card pins both to 30).
_STREAM_CADENCE_FALLBACK = 30


def stream_cadence() -> int:
    """The daemon loop's cadence for this stream (the SOT, 30 s).

    Reads ``daemon_ops.PERIODIC_INTERVALS`` — the same source
    ``verify._live_stream_intervals`` reads, so cadence and the staleness math
    cannot drift. Imported inside the function: daemon_ops owns the import of
    THIS module (its CHECKS table), and a module-level import in the other
    direction would only work by accident.
    """
    try:
        from .daemon_ops import PERIODIC_INTERVALS
        return int(PERIODIC_INTERVALS[STREAM_NAME])
    except Exception:  # pragma: no cover — defensive; the dict is a constant
        return _STREAM_CADENCE_FALLBACK


def effective_scan_interval(cfg=None, path=None) -> int:
    """Seconds between real board scans, honouring both cadences.

    ``max(stream cadence, poll_s)``: the loop cannot wake the stream faster
    than its cadence, and the tick will not scan more often than ``poll_s``.
    At the defaults (30 s / 30 s) this is exactly the stopgap's cadence.
    """
    return max(stream_cadence(), stream_interval(cfg, path))


# ── W3: the daemon-loop entry + the status surface ──────────────────────────

def _tick_message(nudged: int, failed: int, decided: int, backoff=(),
                  suppressed: int = 0, paneless=()) -> str:
    """The stream stamp's human ``message`` for a scan tick.

    The pre-existing shape is preserved verbatim (``"N nudged, M failed, K
    decided"`` / ``"steady"``) so nothing that greps it changes; the backoff
    names the boards currently skipped (t_f1122b7a). A waker that is silently
    skipping a board because its pane is gone must say so in the one field the
    doctor already prints — otherwise "steady" would read healthy forever.

    Same argument for ``suppressed`` (t_ff520296): wakes this tick withheld
    because the gateway notifier had already delivered that exact event are
    named here, so "steady" can never hide a dedupe that is eating events.

    And the same again for ``paneless`` (t_7b2d3dba): boards whose nudge was
    dropped because their orchestrator target has no pane and none is expected.
    That state is PERMANENT by construction — the whole point of the fix is that
    it stops retrying — so if it were not in this message the stream would read
    plain ``steady`` forever on a board nobody is ever waking again. The reason
    is printed with the board because "no pane" and "retired identity" are
    different things for the operator to act on.
    """
    base = (f"{nudged} nudged, {failed} failed, {decided} decided" if decided
            else "steady")
    if suppressed:
        base += f" — {suppressed} wake(s) suppressed as gateway-delivered"
    if paneless:
        names = ", ".join(
            f"{e.get('board')} ({e.get('profile')}: {e.get('reason')})"
            for e in paneless[:3])
        more = f" +{len(paneless) - 3} more" if len(paneless) > 3 else ""
        base += f" — nudge skipped, no pane expected: {names}{more}"
    if backoff:
        names = ", ".join(f"{e.get('board')} ({e.get('retry_in_s')}s)"
                          for e in backoff[:3])
        more = f" +{len(backoff) - 3} more" if len(backoff) > 3 else ""
        return base + f" — backing off: {names}{more}"
    return base


#: The daemon's stream name for the waker — the key in PERIODIC_INTERVALS
#: (daemon_ops), the state file ``~/.hscc/state/orch_waker.json`` (state.py),
#: the row ``hscc verify`` sees, and the field the doctor check reads.
#: (Also referenced by ``stream_cadence`` above.)
STREAM_NAME = "orch_waker"


def read_audit_tail(audit_path=None, lines=5) -> list:
    """Last ``lines`` audit entries as dicts (newest last), [] when absent.

    The JSONL file is the operator's evidence trail; the CLI prints the last
    few lines. Broken lines are skipped (never a crash — a half-written audit
    line must not blind the status view), a missing file reads as empty.
    """
    path = _resolve(audit_path or DEFAULT_AUDIT_PATH)
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.readlines()[-max(0, int(lines)):] if lines else []
    except (FileNotFoundError, OSError):
        return []
    out = []
    for line in raw:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def waker_status(now=None, config_path=None, state_path=None,
                 audit_path=None, audit_lines=5) -> dict:
    """Everything ``hscc orch waker status`` and the doctor check render from.

    Reads (never writes): the config block, the daemon stream state file
    (last tick stamp), the waker's own state file (per-board last-id +
    pending count) and the audit tail. Pure file reads — safe to call from
    a CLI process while the daemon ticks, and it never touches a board DB.
    """
    if now is None:
        now = _real_time()
    cfg = load_config(config_path)
    from . import state as _state
    stream = _state.read_state(STREAM_NAME) or {}
    st = load_state(state_path)
    boards = {}
    for b in sorted(set(st["last"]) | set(st["pending"])):
        boards[b] = {
            "last_id": st["last"].get(b),
            "pending": len(st["pending"].get(b) or []),
        }
    last_tick = stream.get("last_tick")
    # t_7b2d3dba: which boards the waker has STOPPED nudging, and why. The
    # stream message carries the same fact for the human surfaces; this is the
    # machine-readable half, so a doctor row or a `--json` reader can name the
    # board and its reason without parsing prose. Empty when nothing is skipped
    # — a healthy waker's status looks exactly as it did before this key existed.
    skipped = [{
        "board": b, "profile": ent["profile"], "reason": ent["reason"],
        "ticks": ent["n"], "since": ent["at"],
    } for b, ent in sorted(paneless_state(st).items())]
    return {
        "enabled": bool(cfg["enabled"]),
        "config": cfg,
        "paneless_skip": skipped,
        "stream": {
            "name": STREAM_NAME,
            "interval_s": stream_cadence(),
            "scan_every_s": effective_scan_interval(cfg),
            "last_tick": last_tick,
            "tick_age_s": (round(now - last_tick, 1)
                           if isinstance(last_tick, (int, float)) else None),
            "ok": stream.get("ok"),
            "message": stream.get("message"),
        },
        "boards": boards,
        "audit": read_audit_tail(audit_path, audit_lines),
    }


def waker_tick(now=None, config_path=None, state_path=None, paused_path=None,
               profiles_dir=None, hermes_home=None, boards_dir=None,
               audit_path=None, inject=None, read=None, write=None,
               hscc_dir=None) -> dict:
    """One supervised daemon tick: read config -> (scan | skip) -> stamp stream.

    The body of :func:`check_orch_waker` below — i.e. what the ``orch_waker``
    stream in ``daemon_ops.PERIODIC_INTERVALS`` runs every 30 s. The config is
    re-read EVERY tick — that is the whole hot-reload story, exactly like
    ``_autodown_tick``: an ``hscc orch waker disable`` from another process
    takes effect on the next tick without restarting the daemon, and so does a
    knob change.

    Three outcomes, all of which STAMP the stream (that is the point — a
    stream the daemon is deliberately idling must not read as a dead one to
    ``verify``'s staleness math):
      * disabled  -> no scan, no board read, no injection; ``skipped=disabled``.
      * poll gate -> the stream ticks every 30 s (the loop's cadence, the SOT
        verify's per-stream window is built from) but the waker only POLLS at
        ``poll_s``: when less than ``poll_s`` has elapsed since the last scan
        the tick stamps and returns without touching a board. At the default
        ``poll_s=30`` the gate never fires, so the built-in behaves exactly
        like the stopgap.
      * scan      -> :func:`run_tick` (scan -> decide -> inject -> audit) with
        the configured ``debounce_s``/``min_gap_s``/``orch_map``/
        ``fail_threshold``/``backoff_s``.

    Returns the stamped stream entry. NEVER raises: a waker failure must not
    take the stream thread down (:func:`run_tick` already swallows its own
    errors; the guard here also covers the config/state seams around it), and
    a failed tick still stamps — with ``ok: False`` — so the failure is
    VISIBLE instead of looking like a stalled stream.
    """
    if now is None:
        now = _real_time()
    if write is None:
        from .state import write_state as write
    if read is None:
        from .state import read_state as read
    cfg = load_config(config_path)
    entry: dict = {"enabled": bool(cfg["enabled"]), "last_tick": now}
    try:
        if not cfg["enabled"]:
            entry.update(ok=True, skipped="disabled",
                         message="orch-waker disabled (orch_waker.enabled=false)")
            return entry
        poll_s = stream_interval(cfg)
        prev = read(STREAM_NAME) or {}
        # The scan gate compares against the last SCAN, falling back to the
        # last TICK (a restart-adjacent tick still honours the cadence).
        ref = prev.get("last_scan")
        if not isinstance(ref, (int, float)):
            ref = prev.get("last_tick")
        if not isinstance(ref, (int, float)):
            ref = 0.0
        since_scan = now - float(ref)
        if since_scan < poll_s:
            entry.update(ok=True, skipped="poll_gate", last_scan=prev.get("last_scan"),
                         message=f"skipped (poll {poll_s}s, {since_scan:.0f}s since scan)")
            return entry
        # GAP-C-1 fail-closed: board enumeration now depends on Hermes' kanban
        # lib. An EMPTY board set and a BLIND enumeration are different facts —
        # a waker that cannot see the boards must not stamp a healthy tick
        # ("steady"), or doctor/verify would certify a waker that is watching
        # nothing (the silent-inert class t_fa9a2faf just retired).
        report: dict = {}
        decisions = run_tick(
            now=now, state_path=state_path, paused_path=paused_path,
            profiles_dir=profiles_dir, hermes_home=hermes_home,
            boards_dir=boards_dir, audit_path=audit_path, inject=inject,
            report=report,
            debounce_s=cfg["debounce_s"], min_gap_s=cfg["min_gap_s"],
            orch_map=cfg["orch_map"], fail_threshold=cfg["fail_threshold"],
            backoff_s=cfg["backoff_s"], skip_boards=cfg["skip_boards"],
            hscc_dir=hscc_dir, fresh_grace_s=cfg["fresh_grace_s"])
        if report.get("unevaluable"):
            entry.update(ok=False, last_scan=now,
                         boards_unevaluable=True,
                         message="board enumeration unevaluable — kanban lib "
                                 "unreachable; no board could be scanned")
            return entry
        nudged = sum(1 for d in decisions if d.get("ok") is True)
        failed = sum(1 for d in decisions if d.get("ok") is False)
        backoff = report.get("backoff") or []
        # t_ff520296: the count of wakes this tick DROPPED because the gateway
        # notifier had already delivered that exact event. Stamped, not just
        # logged — a dedupe that ate everything must show up as a big number
        # here rather than as a suspiciously quiet "steady".
        suppressed = len(report.get("suppressed") or [])
        # t_7b2d3dba: the boards whose nudge this tick SKIPPED because their
        # orchestrator target has no pane and hscc's own retirement record says
        # none is expected. Stamped for the same reason as `suppressed` — a waker
        # that has stopped speaking to a board must never be able to stamp a bare
        # `steady`, or `verify`/`doctor` would certify it healthy forever.
        paneless = report.get("paneless") or []
        entry.update(ok=True, decisions=len(decisions), nudged=nudged,
                     delivery_failed=failed, last_scan=now,
                     backoff=backoff, suppressed=suppressed,
                     paneless=paneless,
                     message=_tick_message(nudged, failed, len(decisions),
                                           backoff, suppressed, paneless))
        return entry
    except Exception as e:  # noqa: BLE001 — the stream must survive anything
        LOG.exception("orch-waker: daemon tick failed")
        entry.update(ok=False, message=f"tick failed: {e}")
        return entry
    finally:
        # The stamp is what keeps the stream non-stale; write_state adds its
        # own ISO `timestamp` (what verify parses), `last_tick` is the numeric
        # wall-clock this feature's status/doctor read.
        #
        # It goes through `stamp_entry` because this stream's stamp file and the
        # waker's own scan-state file are the SAME path (t_fa9a2faf): a bare
        # write_state would erase {last,pending,sent} and make every board
        # re-tail-start forever — see that helper's docstring for the full
        # collision and why merging is the right half of the fix.
        try:
            write(STREAM_NAME, stamp_entry(state_path, entry))
        except Exception:  # pragma: no cover — write_state itself never raises
            LOG.exception("orch-waker: stream state write failed")


def check_orch_waker() -> bool:
    """The daemon's ``orch_waker`` stream check (PERIODIC_INTERVALS body).

    The CHECKS-table entry in ``daemon_ops.run_daemon_loop`` — so the waker
    rides the loop's standard per-stream machinery: its own supervised
    thread, error isolation from every other stream (a raising check is
    logged and the thread respawned, never taken down), and the same
    per-stream staleness math in ``hscc verify``. ``waker_tick`` stamps the
    stream itself on every path; this wrapper only converts the entry to the
    check-fn truth convention (``ok``) and guarantees a raise cannot escape
    even if the tick's own guard did (defence in depth, matching
    ``post_boot.check_post_boot_relaunch``).
    """
    try:
        return bool(waker_tick().get("ok"))
    except Exception as e:  # pragma: no cover — waker_tick swallows internally
        LOG.exception("orch-waker: stream check raised")
        log_waker_failure(e)
        return False


def log_waker_failure(exc) -> None:
    """Best-effort daemon-log line for a stream-check failure."""
    try:
        from .daemon_ops import log
        log(f"orch-waker check error: {exc}", "ERROR")
    except Exception:  # pragma: no cover — logging must never raise here
        pass


# ── W3: the doctor check ────────────────────────────────────────────────────
#
# ``hscc doctor``'s orch-waker verdict lives HERE rather than in
# ``hscc-bootstrap/doctor.py`` for the same reason ``doctor_node_recovery`` and
# ``doctor_notifier_mask`` are self-contained: the check reads the feature's
# OWN files through the feature's OWN loader, so the doctor can never disagree
# with the daemon about what "enabled" or "last tick" means. doctor.py adapts
# the returned dict to its five Check fields and nothing else.

#: The check name as it prints in the doctor checklist and in ``--json``.
CHECK_NAME = "orch-waker (orchestrator waker)"

#: Freshness budget: the stream must have ticked within ``2 * poll_s + this``.
#: Two full missed ticks is the same tolerance verify uses for any stream; the
#: +60 absorbs a slow tick (the daemon may be mid-sweep) without crying wolf.
DOCTOR_SLACK_S = 60

#: The daemon's pid file, as a ``~``-template resolved AT CALL TIME (never at
#: import, matching DEFAULT_STATE_PATH): the suite's autouse fixture redirects
#: ``~/.hscc`` at runtime, and a baked-in path would read the operator's live
#: daemon instead of the per-test one.
DAEMON_PID_PATH = "~/.hscc/daemon.pid"


def _daemon_pid_alive(pid_file=None) -> bool:
    """Is a daemon process alive? (pid file + ``os.kill(pid, 0)``, read-only).

    Deliberately NOT ``daemon_ops.daemon_liveness``: importing daemon_ops from
    here would be a cycle (daemon_ops imports this module for its CHECKS
    table), and the doctor only needs the one bit — is anything ticking.
    Never raises; an unreadable/absent pid file reads "not running".
    """
    path = _resolve(pid_file or DAEMON_PID_PATH)
    try:
        with open(path) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def tick_freshness_limit_s(poll_s) -> float:
    """The doctor's freshness budget for a stream ticking every ``poll_s``."""
    return 2 * float(poll_s) + DOCTOR_SLACK_S


def _daemon_predates_build(pid_file=None, build_file=None) -> bool:
    """Did the RUNNING daemon start before this build of the waker landed?

    The upgrade race the fatal verdict must never mis-fire on: doctor is
    bootstrap's Stage-1 gate and the daemon restart is a LATER stage, so
    during an upgrade the live daemon was started from code that has no
    waker stream at all. "Enabled + daemon alive + never stamped" only proves
    broken wiring when the running process is newer than the module — the
    signal available out-of-process is file mtimes: the pid file is written at
    daemon start, so ``pid mtime >= orch_waker.py mtime`` means the daemon
    could have stamped and did not (broken); an older pid means it never could
    (upgrade). Either stat failing answers False — an unverdictable check must
    not sink an install (the same fail-open posture as the not-running case).
    """
    try:
        path = _resolve(pid_file or DAEMON_PID_PATH)
        started = os.path.getmtime(path)
        built = os.path.getmtime(build_file or __file__)
    except OSError:
        return False
    return started < built


def _waker_files(root) -> tuple:
    """The two artefacts that prove the waker lives at ``root``.

    ``(config file, stream stamp)`` — exactly what this module's OWN writers
    create at a root: :func:`set_enabled` (and the CLI) write
    ``<root>/orch_waker.json``, the leaf of :data:`DEFAULT_CONFIG_PATH`, and the
    daemon's tick stamps ``<root>/state/orch_waker.json`` through
    ``state.write_state``. The daemon pid file is deliberately NOT one of them:
    it belongs to ``daemon_ops``, not to the waker, and counting it would let a
    stray pid file certify a root the waker has never written to — which is
    precisely how :func:`doctor_check`'s fatal branch could fire.
    """
    return (os.path.join(root, os.path.basename(DEFAULT_CONFIG_PATH)),
            os.path.join(root, "state", f"{STREAM_NAME}.json"))


def _root_holds_waker(root) -> bool:
    """Has ``root`` EVER held a waker artefact?

    Not a verdict — the only question it answers is "has anything of this
    subject ever been written here", and it exists so the redirect guard can
    tell a root where the waker was never set up (absence is the honest answer)
    apart from a root that was never a waker root at all (absence is an
    artefact of the caller's read). One ``isfile`` per artefact, no reads.
    """
    return any(os.path.isfile(p) for p in _waker_files(root))


def _canonical_root() -> str:
    """The root the waker's OWN writers resolve to: HOME-derived, no environment.

    ONE derivation, used for both sides of the guard in
    :func:`_honour_waker_root`, so the canonical side and the redirected side
    are always the same shape (the t_adb66608 pattern in
    ``cron_watchers._dirs``). It consults no ``HSCC_DIR`` — a per-process
    variable cannot name the root of state whose writers (the daemon, the CLI)
    never see it.
    """
    return os.path.dirname(config_path())


def _honour_waker_root(hscc_dir):
    """Decide which root this read may use, and say so when the ask is refused.

    Returns ``(root_or_None, note)``. A root named by the caller is obeyed
    exactly — that is t_e9b0f048's seam, ONE caller threading the SAME root
    through both sides of one call — UNLESS it has never held a single artefact
    of the waker while the canonical root holds one. Such a root has never been a
    waker root at all; obeying it would report "never ticked" (and fatal RED, once
    a pid file happens to sit there) about a waker that stamped seconds ago. Then
    the read moves to the canonical root and ``note`` carries a WARN naming both,
    so the row describes reality instead of the empty directory it was aimed at
    (t_be690204, the same failure t_adb66608 closed for the watcher ledger).

    With no ``hscc_dir`` — what the doctor's row does now — it returns
    ``(None, "")`` and the plain HOME-bound read happens. The ``realpath``
    compare comes first so the production default (``HSCC_DIR`` left at
    bootstrap.sh's ``$HOME/.hscc``) costs no extra stat at all.
    """
    if not hscc_dir:
        return None, ""
    asked = _resolve(hscc_dir)
    canon = _canonical_root()
    if (os.path.realpath(asked) == os.path.realpath(canon)
            or _root_holds_waker(asked)
            or not _root_holds_waker(canon)):
        return asked, ""
    return canon, (
        f"WARN: {asked} holds no orch-waker artefact (no "
        f"{os.path.basename(DEFAULT_CONFIG_PATH)}, no state/{STREAM_NAME}.json) "
        f"but {canon} does — HSCC_DIR is not an orch-waker root relocation "
        f"(every writer here resolves from HOME), so this row reads the waker "
        f"at {canon} instead of calling it absent (t_be690204)")


def doctor_check(now=None, config_path=None, state_dir=None,
                 stream_state=None, _daemon_running=None,
                 hscc_dir=None, _predates_build=None) -> dict:
    """Doctor verdict: is the built-in waker alive and doing its job?

    The public half is the redirect policy (:func:`_honour_waker_root`); the
    verdict branches themselves live in :func:`_doctor_check` and are unchanged
    by this card. Splitting it this way keeps every verdict string byte-identical
    (the branches are pinned elsewhere) while making the one rule here auditable
    in one function: **the read happens at the root the writers can reach, and a
    refused redirect is reported, not obeyed silently.**
    """
    root, note = _honour_waker_root(hscc_dir)
    res = _doctor_check(now=now, config_path=config_path, state_dir=state_dir,
                        stream_state=stream_state,
                        _daemon_running=_daemon_running, hscc_dir=root,
                        _predates_build=_predates_build)
    if note:
        res = dict(res, detail=f"{note}; {res['detail']}")
    return res


def _doctor_check(now=None, config_path=None, state_dir=None,
                  stream_state=None, _daemon_running=None,
                  hscc_dir=None, _predates_build=None) -> dict:
    """Doctor verdict: is the built-in waker alive and doing its job?

    * ``disabled``                -> ok, detail says ``disabled`` (the operator
      turned it off; that is a choice, not a fault, and must not read red).
    * enabled + fresh tick        -> ok, detail names the age and the budget.
    * enabled + stale tick        -> ok=False, ``fatal=False`` → doctor prints
      it as a WARNING (○): the loop is alive but this stream is behind.
    * enabled + never ticked AND the daemon is running -> ok=False,
      ``fatal=True`` → doctor prints RED (✗): the feature is on, something is
      ticking, and this stream has never stamped, so the wiring itself is
      broken (a daemon older than this build, an import failure, wrong dir).
    * enabled + never ticked AND no daemon running -> ok=False,
      ``fatal=False``: the honest verdict is "nothing is ticking", NOT a broken
      waker. It must not be fatal: ``doctor`` is bootstrap's Stage-1 hard gate
      and runs before the daemon has ever started, so a fatal here would stop
      an install over a service that has not had a chance to run.

    Reads only (config + the stream state file), so it is safe to run while the
    daemon ticks and it never touches a board DB. ``stream_state=`` injects the
    stream entry and ``_daemon_running=`` the liveness probe (tests); otherwise
    they read ``<state_dir>/orch_waker.json`` / ``<root>/daemon.pid``.
    ``hscc_dir=`` relocates the WHOLE ``~/.hscc`` root for this read (config,
    stream state and the daemon pid file together, so one call cannot mix
    roots). It is t_e9b0f048's CALLER-THREADED seam and nothing more: pass it
    only when the SAME root was threaded through this subject's writers too.
    It is no longer fed by the environment — ``run_doctor`` hands this row no
    root at all (``FEATURE_CHECK_ROWS`` declares ``row_kwargs=()``;
    t_be690204), because every writer here resolves from ``$HOME``
    (:data:`DEFAULT_CONFIG_PATH`, the stream stamp through ``state.STATE_DIR``,
    :data:`DAEMON_PID_PATH`) and none of them reads ``HSCC_DIR``. The old
    justification — a sandboxed bootstrap must not read the OPERATOR's
    ``daemon.pid`` — is exactly what t_adb66608 rejected for the watcher
    ledger: a relocated root nothing can write to is not a sandbox, it is an
    empty directory, and the row answered "the daemon is not running" about a
    daemon that had ticked seconds ago (and RED once a pid file sat there — both
    measured, t_be690204). :func:`_honour_waker_root` is what enforces that; a
    root that owns its own waker artefacts is still obeyed exactly. Without the
    env var every path is the plain ``~/.hscc`` default.
    ``_predates_build=`` injects the upgrade-race probe (tests; the real one
    is :func:`_daemon_predates_build`, which needs NO injection because the
    pid file it stats is the same file the default liveness probe read).
    Never raises: an unreadable state file is "never ticked", an unreadable
    config falls back to the defaults exactly as the daemon's tick does, so
    doctor and daemon always agree.
    """
    if now is None:
        now = _real_time()
    pid_file = None
    if hscc_dir:
        # The root here is already the guard's verdict (see doctor_check): the
        # caller's own root, or the canonical one when that root has never held
        # a waker artefact. Everything below resolves under that ONE root.
        root = _resolve(hscc_dir)
        config_leaf = os.path.basename(DEFAULT_CONFIG_PATH)
        if config_path is None:
            config_path = os.path.join(root, config_leaf)
        if state_dir is None:
            state_dir = os.path.join(root, "state")
        pid_file = os.path.join(root, "daemon.pid")
        if _daemon_running is None:
            _daemon_running = lambda: _daemon_pid_alive(pid_file)  # noqa: E731
    if _daemon_running is None:
        _daemon_running = _daemon_pid_alive
    if _predates_build is None:
        _predates_build = lambda: _daemon_predates_build(pid_file)  # noqa: E731
    cfg = load_config(config_path)
    limit = tick_freshness_limit_s(stream_interval(cfg))
    fix = ("start/restart the hscc daemon (`hscc start`) and re-run; if it "
           "stays red check ~/.hscc/daemon.log for an orch-waker error")

    if not cfg["enabled"]:
        return {"name": CHECK_NAME, "ok": True, "fatal": False,
                "detail": "disabled (orch_waker.enabled=false)",
                "fix": "re-enable with `hscc orch waker enable` when you want "
                       "orchestrators woken again"}

    if stream_state is None:
        stream_state = _read_stream_state(state_dir)
    last_tick = (stream_state or {}).get("last_tick")
    if not isinstance(last_tick, (int, float)):
        state_hint = (os.path.join(_resolve(state_dir), f"{STREAM_NAME}.json")
                      if state_dir else "~/.hscc/state/orch_waker.json")
        running = _daemon_running()   # probe ONCE: a restart mid-check must
        # not flip the verdict between the liveness bit and the age comparison.
        if running and not _predates_build():
            return {"name": CHECK_NAME, "ok": False, "fatal": True,
                    "detail": f"ENABLED but never ticked while the daemon runs "
                              f"(no stream state at {state_hint})",
                    "fix": fix}
        if _daemon_running():
            # Upgrade race, not broken wiring: doctor is Stage 1, the daemon
            # restart is a LATER stage, so this live daemon was started from
            # code without the waker stream. Warn; it goes green on its own
            # after the restart.
            return {"name": CHECK_NAME, "ok": False, "fatal": False,
                    "detail": "enabled but the RUNNING daemon predates this "
                              "build (never ticked yet) — the daemon restart "
                              "later in bootstrap starts the stream",
                    "fix": fix}
        return {"name": CHECK_NAME, "ok": False, "fatal": False,
                "detail": "enabled but the daemon is not running — nothing "
                          "ticks (start it with `hscc start`)",
                "fix": fix}

    age = now - float(last_tick)
    if age > limit:
        return {"name": CHECK_NAME, "ok": False, "fatal": False,
                "detail": f"stale: last tick {age:.0f}s ago "
                          f"(budget {limit:.0f}s = 2*{cfg['poll_s']}s+{DOCTOR_SLACK_S}s)",
                "fix": fix}
    if stream_state.get("ok") is False:
        # A tick that stamped itself FAILED (GAP-C-1: e.g. board enumeration was
        # unevaluable because the kanban lib is unreachable) is a FRESH tick, so
        # the staleness math above cannot see it. Without this row the doctor
        # would print "enabled, last tick 5s ago" for a waker that scanned
        # nothing — exactly the healthy-looking-and-inert read this feature has
        # already shipped once. Warn, not fatal: the loop is alive.
        why = str(stream_state.get("message") or "last tick reported ok=False")
        return {"name": CHECK_NAME, "ok": False, "fatal": False,
                "detail": f"enabled but the last tick FAILED: {why[:160]}",
                "fix": ("fix the cause named in the message, then re-run; "
                        "the stream stamps every tick so this clears on its own")}
    return {"name": CHECK_NAME, "ok": True, "fatal": False,
            "detail": (f"enabled, last tick {age:.0f}s ago "
                       f"(budget {limit:.0f}s, poll {cfg['poll_s']}s)"),
            "fix": ""}


def _read_stream_state(state_dir=None) -> dict:
    """The waker stream's state entry ({} when absent/unreadable).

    Uses the daemon's own ``state`` reader when no explicit dir is given — the
    same funnel the check function writes through, including its test-time
    redirect — and a plain JSON read otherwise (doctor may be pointed at a
    throwaway tree). Never raises.
    """
    if state_dir is None:
        try:
            from .state import read_state
            return read_state(STREAM_NAME) or {}
        except Exception:  # pragma: no cover — defensive, read_state is local
            return {}
    path = os.path.join(_resolve(state_dir), f"{STREAM_NAME}.json")
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


#: One shared ``warned`` set for the daemon loop: "unreadable board" warns once
#: per board per *run*, matching the stopgap (tick's fresh set would re-warn
#: every 30 s tick forever).
_WARNED_ONCE = set()


def run_tick(now=None, boards=None, state_path=None, paused_path=None,
             profiles_dir=None, hermes_home=None, boards_dir=None,
             inject=None, has_orch=None, repl=None, mode="auto",
             audit_path=None, warned=None, report=None,
             debounce_s=DEBOUNCE_S, min_gap_s=MIN_GAP_S,
             orch_map=None, fail_threshold=DEFAULT_FAIL_THRESHOLD,
             backoff_s=DEFAULT_BACKOFF_S, wake_ledger=None, skip_boards=(),
             paneless=None, hscc_dir=None,
             fresh_grace_s=DEFAULT_FRESH_GRACE_S):
    """One waker pass wired end to end: scan -> decide -> inject -> audit.

    The public entry (W3 calls it every ~30 s from the daemon loop). Defaults
    plug in the real seams — paused file, ``orch_map``-then-``<board>-orch``
    resolution, in-process repl_inject delivery at ``mode="auto"`` and the JSONL
    audit — while every one of them stays injectable for tests. Returns
    ``tick``'s decision list; NEVER raises: any unexpected failure is logged and
    swallowed, because the daemon calls this forever and a waker that dies
    silently stops waking every orchestrator.

    ``orch_map`` is threaded into BOTH seams that resolve a target — the
    ``has_orch`` gate and the ``make_inject`` delivery — because they must agree:
    a board whose mapped profile exists is a target for both, and one resolved
    differently by the two would either be nudged at the wrong pane or silently
    never nudged. When the caller passes its own ``inject`` the map goes to the
    gate only, and that inject owns its own resolution.

    ``report`` is passed through to :func:`tick` (see its contract) so the
    daemon can tell "no boards to scan" apart from "cannot see the boards".
    A swallowed exception means the scan told us nothing at all, so an
    injected ``report`` is marked unevaluable here too — a failure must never
    be reported as a healthy empty pass.

    ``paneless`` / ``hscc_dir`` (t_7b2d3dba) are the pane-expectation gate and
    the root ``main_orch`` reads for the main orchestrator's identity. Both are
    defaulted here, and the default checker is built ONLY when this call also
    owns its delivery (``inject is None``) — see the comment at the wiring.
    """
    try:
        def _resolve(board):
            return resolve_orch(board, profiles_dir, hermes_home, orch_map)

        # The pane-expectation verdict is wired ONLY when this tick also owns its
        # delivery, because the checker reads tmux through the very same ``repl``
        # module delivery reads (and would otherwise sweep a live tmux server on
        # behalf of a caller that replaced delivery and never asked for a sweep).
        # A caller that brings its own ``inject`` owns its own answer; if it also
        # wants the gate it passes ``paneless=``. Leaving the gate off for those
        # callers keeps every pre-t_7b2d3dba call site behaving exactly as before.
        own_delivery = inject is None
        if own_delivery:
            inject = make_inject(repl=repl, mode=mode, profiles_dir=profiles_dir,
                                 hermes_home=hermes_home, audit_path=audit_path,
                                 orch_map=orch_map)
            if paneless is None:
                paneless = make_paneless_checker(profiles_dir=profiles_dir,
                                                 hermes_home=hermes_home,
                                                 repl=repl, hscc_dir=hscc_dir,
                                                 fresh_grace_s=fresh_grace_s,
                                                 now=now)

        return tick(
            now=now,
            boards=boards,
            paused=read_paused(paused_path) | set(skip_boards or ()),
            has_orch=has_orch if has_orch is not None else _resolve,
            inject=inject,
            state_path=state_path, boards_dir=boards_dir,
            hermes_home=hermes_home,
            warned=_WARNED_ONCE if warned is None else warned,
            report=report,
            debounce_s=debounce_s, min_gap_s=min_gap_s,
            orch_map=orch_map, fail_threshold=fail_threshold,
            backoff_s=backoff_s, wake_ledger=wake_ledger,
            paneless=paneless,
            # t_a5970748: the terminal no-pane rule reads the SAME checker
            # instance as the pane-expectation gate (``getattr`` — a caller
            # that brought a plain callable gets None, i.e. no probe and the
            # pre-t_a5970748 behaviour verbatim), so the whole pass costs
            # one hermes_panes() sweep, never one per seam.
            no_pane=getattr(paneless, "probe", None))
    except Exception:  # noqa: BLE001 — the daemon loop must survive anything
        LOG.exception("orch-waker: tick failed — will retry next tick")
        if report is not None:
            report["unevaluable"] = True
        return []

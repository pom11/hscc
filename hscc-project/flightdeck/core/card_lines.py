"""card_lines.py — the Card-lines grammar and its lint (nested projects).

Design: ``docs/design/2026-12-24-nested-projects.md``, section "Card lines".
Orchestrators create cards with the native tools, so the facts live in the
card BODY, one per line, at the START of a line::

    Effort: checkout
    Uses: staging (write)
    Waits for: shop-api/t_1234abcd

This module is pure decision logic, no I/O: the tree (:mod:`.tree`) and the
card-status reader are *injected* by the caller, so tests never touch the
filesystem or a board.

Grammar law — exact, not forgiving:

* a line counts only with ZERO indent and the exact label plus ``": "``;
  indented or mid-line mentions are prose, never declarations;
* labels are case-sensitive — ``uses:`` is prose, not a declaration;
* ``Effort:`` appears AT MOST ONCE (a second one is malformed, and the
  offending line is named); ``Uses:`` and ``Waits for:`` repeat, one per
  line, kept in body order;
* ``Uses:`` demands ``<resource> (write)`` or ``<resource> (read)``;
* ``Waits for:`` demands exactly ``<board>/<task>``, one slash, no spaces;
* an empty value for any label is malformed.

Lint law (design): "An unknown effort, resource or card is a lint error and
holds the card with that reason. It is never ignored." Every reason is
prefixed ``line <n>: <raw> — `` so the held card always NAMES the offending
line. :func:`lint_card_lines` NEVER raises: a malformed body comes back as a
reason too, which is what makes the dispatch gate's fail direction sound —
a card that declares lines (even brokenly) is held with the parse error as
the reason, a card that declares nothing starts as today.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Mapping

from .tree import Tree

#: Exact start-of-line labels, no indent allowed (design: "at the start of a line").
_LABELS = ("Effort", "Uses", "Waits for")

_LABEL_RE = re.compile(r"(Effort|Uses|Waits for):")

#: ``Uses:`` demands exactly ``<resource> (<mode>)``; the two modes are the
#: design's — a read never holds the one-writer lock, a write does.
_USES_VALUE_RE = re.compile(r"^(?P<resource>\S+) \((?P<mode>write|read)\)$")

#: ``Waits for:`` demands exactly ``<board>/<task>`` — one slash, neither
#: side empty, no whitespace inside either side.
_WAITS_VALUE_RE = re.compile(r"^(?P<board>[^\s/]+)/(?P<task>[^\s/]+)$")

_USES_MODE_HINT = "expected '<resource> (write)' or '<resource> (read)'"

#: Status(es) of a wait target that release the wait (design part 3:
#: "`Waits for:` holds a ready card until the named card is done",
#: NESTED 06 t_c097bd82; NESTED 11b point 1: a card archived AFTER
#: completion is done-and-tidied — "archived" with completed_at set
#: releases too). Every other answer, including a target that merely
#: EXISTS, holds the waiting card.
WAIT_DONE = "done"


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class CardLinesError(Exception):
    """Base class for card-line errors."""


class MalformedCardLineError(CardLinesError):
    """A declaration line does not match the grammar.

    :attr:`line` is the 1-based body line number and :attr:`text` the raw
    line — the two facts the design demands of every lint error ("names the
    offending line").
    """

    def __init__(self, line: int, text: str, detail: str) -> None:
        self.line = line
        self.text = text
        self.detail = detail
        super().__init__(f"line {line}: {text} — {detail}")


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Use:
    """One ``Uses:`` declaration: a resource and its access mode."""

    resource: str
    mode: str  # write | read
    line: int


@dataclass(frozen=True)
class WaitRef:
    """One ``Waits for:`` declaration: a card on some board."""

    board: str
    task: str
    line: int

    @property
    def qualified(self) -> str:
        return f"{self.board}/{self.task}"


@dataclass
class CardLines:
    """The declarations of one card body, in body order."""

    effort: str | None = None
    effort_line: int | None = None
    uses: list[Use] = field(default_factory=list)
    waits: list[WaitRef] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Parse
# --------------------------------------------------------------------------- #

def parse_card_lines(body: str) -> CardLines:
    """Extract the Card-line declarations from a card body.

    Raises :class:`MalformedCardLineError` at the FIRST declaration line that
    does not match the grammar — malformed lines are rejected, never
    silently dropped, and the error names the offending line.
    """
    out = CardLines()
    for idx, raw in enumerate(body.splitlines(), start=1):
        m = _LABEL_RE.match(raw)
        if m is None:
            continue  # not a declaration line at all (indent, case, or prose)
        label = m.group(1)
        value = raw[m.end():].strip()
        if label == "Effort":
            if not value:
                raise MalformedCardLineError(idx, raw, "Effort needs a name")
            if out.effort is not None:
                raise MalformedCardLineError(
                    idx, raw,
                    f"a card declares one Effort (already '{out.effort}' "
                    f"on line {out.effort_line})")
            out.effort = value
            out.effort_line = idx
        elif label == "Uses":
            um = _USES_VALUE_RE.match(value)
            if um is None:
                raise MalformedCardLineError(idx, raw, _USES_MODE_HINT)
            out.uses.append(
                Use(um.group("resource"), um.group("mode"), idx))
        else:  # "Waits for"
            wm = _WAITS_VALUE_RE.match(value)
            if wm is None:
                raise MalformedCardLineError(
                    idx, raw, "expected '<board>/<task-id>'")
            out.waits.append(
                WaitRef(wm.group("board"), wm.group("task"), idx))
    return out


def _is_declaration(raw: str) -> bool:
    """True when this line starts with an exact label, valid or broken.

    ``Uses: staging`` is a broken DECLARATION, ``Uses: staging (write)`` a
    good one; a mid-sentence ``uses:`` stays prose.
    """
    return _LABEL_RE.match(raw) is not None


def declares_text(body: str) -> bool:
    """Does this body carry declaration lines — valid or broken?

    The gate's fast-path predicate and fail-direction probe: a label at
    line start participates, whether or not its value parses (a body whose
    lines cannot parse still DECLARES and must be held, never treated as
    ordinary); a mid-sentence ``uses:`` stays prose.
    """
    return any(_is_declaration(raw) for raw in body.splitlines())


def declares(card: CardLines) -> bool:
    """Does this parsed card declare any line?"""
    return bool(card.effort or card.uses or card.waits)


# --------------------------------------------------------------------------- #
# Lint
# --------------------------------------------------------------------------- #


def lint_card_lines(
    card: CardLines,
    *,
    tree: Tree | None = None,
    default_effort: str | None = None,
    resolve: Callable[[WaitRef], str | None] | None = None,
) -> list[str]:
    """Every reason this declared card must be HELD for; [] when clean.

    * ``tree`` — the parsed tree (:func:`tree.load_tree`). No tree means no
      effort/resource can be known: a declared ``Effort:`` or ``Uses:`` is
      then unknown, i.e. held, never waved through.
    * ``default_effort`` — the one effort of this card's board, applied when
      the card omits ``Effort:`` (design: it "may be left out when the board
      belongs to exactly one effort"). The CALLER decides which effort that
      is; this function only applies it.
    * ``resolve`` — ``target(wait_ref) -> str | dict | None`` for each wait
      target: a bare status, or the target RECORD (``{"status",
      "completed_at", ...}`` — what the gate's get_running actually reads);
      ``None`` = missing. ``"done"`` releases, and so does ``"archived"``
      WITH ``completed_at`` set (NESTED 11b point 1: the fleet archives
      finished cards routinely); every other live status holds NAMING that
      status, and an archived target WITHOUT completed_at holds as
      archived-UNFINISHED. A resolver that RAISES — unreadable board,
      unregistered
      ref — yields a per-ref "cannot be verified" reason naming the ref
      and the fault: an unresolvable wait is a named fail-closed hold,
      never a pass, and never an exception out of lint. With NO
      resolver wired, a declared wait CANNOT be verified — fail-closed.

    Never raises: a malformed body is reported as a reason.
    """
    reasons: list[str] = []

    effort = card.effort if card.effort is not None else default_effort

    if card.effort is not None:
        assert card.effort_line is not None
        node = tree.node(card.effort) if tree is not None else None
        if node is None:
            reasons.append(
                f"line {card.effort_line}: Effort: {card.effort} — "
                f"unknown effort '{card.effort}'")
        elif node.kind != "effort":
            reasons.append(
                f"line {card.effort_line}: Effort: {card.effort} — "
                f"'{card.effort}' is a {node.kind}, not an effort")

    for u in card.uses:
        # Resource names resolve against the effort's inherited set
        # (resources_for: nearest definition wins). Without a resolvable
        # effort nothing is knowable — an unknown resource stays unknown.
        known = set()
        if tree is not None and effort is not None and tree.node(effort) is not None:
            known = {r.name for r in tree.resources_for(effort)}
        if u.resource not in known:
            reasons.append(
                f"line {u.line}: Uses: {u.resource} ({u.mode}) — "
                f"unknown resource '{u.resource}'")

    for w in card.waits:
        if resolve is None:
            reasons.append(
                f"line {w.line}: Waits for: {w.qualified} — "
                "card status cannot be verified (no resolver wired)")
            continue
        try:
            target = resolve(w)
        except Exception as exc:                                # noqa: BLE001
            # Unresolvable ref = named fail-closed hold (NESTED 06): the
            # resolver reads live boards; a fault is an ANSWER ("not
            # knowable"), never something lint may leak or pass over.
            reasons.append(
                f"line {w.line}: Waits for: {w.qualified} — "
                f"card {w.qualified} cannot be verified "
                f"({type(exc).__name__}: {exc})")
            continue
        # A resolver may answer a bare status (the NESTED 06 shape) or the
        # TARGET RECORD — what the gate's get_running actually reads. The
        # record adds the ONE signal a bare status lacks: completed_at.
        if isinstance(target, Mapping):
            status = target.get("status")
            completed_at = target.get("completed_at")
        else:
            status, completed_at = target, None
        if status is None:
            reasons.append(
                f"line {w.line}: Waits for: {w.qualified} — "
                f"card {w.qualified} is missing")
        elif status == WAIT_DONE or (status == "archived" and completed_at):
            # FINISHED either way: 'done', or archived AFTER completion — the
            # fleet archives finished cards routinely (NESTED 11b point 1);
            # a waiter on one has waited for nothing.
            pass
        elif status == "archived":
            reasons.append(
                f"line {w.line}: Waits for: {w.qualified} — "
                f"card {w.qualified} was archived unfinished "
                f"(status 'archived', no completed_at)")
        else:
            # "holds a ready card until the named card is done" — the
            # wait's own status names the hold.
            reasons.append(
                f"line {w.line}: Waits for: {w.qualified} — "
                f"card {w.qualified} is not done (status '{status}')")

    return reasons


def lint_card_lines_text(
    body: str,
    *,
    tree: Tree | None = None,
    default_effort: str | None = None,
    resolve: Callable[[WaitRef], str | None] | None = None,
) -> list[str]:
    """Lint a raw card body: parse errors surface as reasons, never raise.

    This is the gate-facing entry point — the whole design fail direction in
    one call: no reasons means "ordinary card, start as today"; any reason
    means "hold the card with that reason".
    """
    try:
        card = parse_card_lines(body)
    except MalformedCardLineError as err:
        return [f"line {err.line}: {err.text} — {err.detail}"]
    return lint_card_lines(
        card, tree=tree, default_effort=default_effort, resolve=resolve)


# --------------------------------------------------------------------------- #
# Wait cycles (design part 3: "Wait cycles are reported by lint and by status")
# --------------------------------------------------------------------------- #

def wait_cycles(
    cards: Mapping[str, tuple[CardLines, str]],
) -> list[list[str]]:
    """Every wait cycle among these cards, each as the ring of qualified ids.

    ``cards`` maps a qualified id ``"<board>/<task>"`` to
    ``(parsed_card_lines, its_board)`` — a wait edge counts only when its
    target is among the given cards (a wait on a card nobody handed in is
    someone else's status row, not a cycle). A card waiting on itself is a
    1-ring. Deterministic: cards are walked in mapping order, rings start at
    their smallest id, and each ring is reported once.
    """
    # Edges, resolved through each card's own board as origin.
    edges: dict[str, list[str]] = {}
    for card_id, (card, board) in cards.items():
        succ: list[str] = []
        for w in card.waits:
            target = f"{w.board or board}/{w.task}"
            if target in cards:
                succ.append(target)
        edges[card_id] = succ

    # Tarjan SCC (iterative); a component is a cycle iff it has a cycle
    # inside it: size > 1, or a self-edge.
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []
    counter = [0]

    def strongconnect(root: str) -> None:
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, pi = work[-1]
            if pi == 0:
                index[node] = low[node] = counter[0]
                counter[0] += 1
                stack.append(node)
                on_stack.add(node)
            advanced = False
            succs = edges.get(node, [])
            for i in range(pi, len(succs)):
                w = succs[i]
                if w not in index:
                    work[-1] = (node, i + 1)
                    work.append((w, 0))
                    advanced = True
                    break
                if w in on_stack:
                    low[node] = min(low[node], index[w])
            if advanced:
                continue
            if low[node] == index[node]:
                comp: list[str] = []
                while True:
                    top = stack.pop()
                    on_stack.discard(top)
                    comp.append(top)
                    if top == node:
                        break
                sccs.append(comp)
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])

    for card_id in cards:
        if card_id not in index:
            strongconnect(card_id)

    cycles: list[list[str]] = []
    for comp in sccs:
        comp_set = set(comp)
        has_cycle = len(comp) > 1 or any(
            card_id in edges.get(card_id, []) for card_id in comp)
        if not has_cycle:
            continue
        # Ring order: start at the smallest id, follow edges that stay in
        # the component. Every node here sits on a cycle path; for the
        # common 1-in/1-out ring this is exactly the ring.
        start = min(comp)
        ring = [start]
        seen = {start}
        cur = start
        while True:
            nxts = [t for t in edges.get(cur, []) if t in comp_set]
            if not nxts:
                break
            nxt = next((t for t in nxts if t not in seen), nxts[0])
            if nxt == start and len(ring) > 1:
                break
            if nxt in seen and nxt != start:
                break
            if nxt == start:
                break
            ring.append(nxt)
            seen.add(nxt)
            cur = nxt
        cycles.append(ring)
    return cycles

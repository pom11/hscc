"""Finding 5 (card t_21c9f2a1): docs/ops/daemon-config.md mirrors the code.

THE LAW, tree-wide
------------------
Every daemon-plane setting must have a row on the page, and every row must
name a setting the code still reads. The page is the only place an operator
looks; a setting that exists in code but not on the page is a setting nobody
can find, and a row whose name left the code is a lie in the manual.

DERIVATION (same walk as test_guard_env_law_t_ed79b832.py)
----------------------------------------------------------
The code side is every top-level ``hscc_daemon/*.py`` module (NON-recursive,
``tests/`` excluded — the same glob the guard-env law file walks), and the
expected names are the ``HSCC_``-shaped *string literals* in those modules:
a string literal is how an env is actually looked up
(``os.environ.get("X")``, ``guard_env.read_int("X", ...)``). This is
deliberately tighter than a text grep: ``HSCC_CLUSTER`` (a module CONSTANT),
``_CELLAR_HSCC_RE`` (an identifier whose tail matches the shape) and the
docstring mentions of retired knobs (``HSCC_HEAL_BREAKER_SUSPEND_S``) are
NOT settings, and grepping would demand rows for all three.

The page side is the enforced table only: rows of the form
``| `HSCC_NAME` | default | ... |``. Prose and the appendices stay free to
name things — they are not the contract.

DEFAULTS
--------
For every ``guard_env.read_int``/``read_float`` site whose default
``ast.literal_eval`` can evaluate (a literal, or one literal expression like
``64 * 1024 * 1024``), the row's default cell must parse as a number and
equal it. A computed default (``read_int(..., default)`` —
api_route_sweep.py) only owes the row, and the row says what the value is.

Red if a new setting has no row, if a row goes stale, if a name gains a
second row, or if a numeric default drifts.

Red on the page minus one row, this exact command, raw: the missing name
named in the assertion. Green: every name in code, exactly one row each.
"""

import ast
import pathlib
import re

import pytest

# Same anchor idiom as the guard-env law file: THIS file's home, never an
# import of a module that may not exist yet.
DAEMON_DIR = pathlib.Path(__file__).resolve().parent.parent
PAGE = DAEMON_DIR.parent / "docs" / "ops" / "daemon-config.md"

ENV_NAME = re.compile(r"^HSCC_[A-Z0-9_]+$")
ROW = re.compile(r"^\| `(HSCC_[A-Z0-9_]+)`\s*\|\s*([^|]*?)\s*\|", re.M)


def _code_names():
    """name -> sorted modules, for every HSCC_ string literal in the
    top-level daemon modules (the enforced scope)."""
    names = {}
    for path in sorted(DAEMON_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and ENV_NAME.match(node.value)):
                names.setdefault(node.value, set()).add(path.name)
    return {n: sorted(f) for n, f in names.items()}


def _reader_defaults():
    """name -> literal-eval-able default value (None = computed, unchecked)."""
    defaults = {}
    for path in sorted(DAEMON_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("read_int", "read_float")
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in ("guard_env", "_guard_env")
                    and len(node.args) == 2
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                name = node.args[0].value
                try:
                    defaults[name] = ast.literal_eval(node.args[1])
                except (ValueError, SyntaxError):
                    defaults[name] = None  # computed default: row only
    return defaults


def _page_rows():
    """[(name, default-cell), ...] in page order."""
    return ROW.findall(PAGE.read_text())


CODE = _code_names()
ROWS = _page_rows()
DOCUMENTED = [name for name, _ in ROWS]
READER_DEFAULTS = _reader_defaults()


def test_page_exists_and_has_rows():
    assert PAGE.is_file(), f"missing {PAGE}"
    assert ROWS, "the page names zero settings — the table was lost"


def test_no_name_gains_a_second_row():
    dupes = {n for n in DOCUMENTED if DOCUMENTED.count(n) > 1}
    assert not dupes, f"a setting may hold only ONE row: {sorted(dupes)}"


@pytest.mark.parametrize("name", sorted(CODE))
def test_every_setting_has_a_row(name):
    assert name in DOCUMENTED, (
        f"{name} is read at {', '.join(CODE[name])} but has no row — add it "
        f"to {PAGE.relative_to(DAEMON_DIR.parent)} (name | default | gates)")


@pytest.mark.parametrize("name", sorted(set(DOCUMENTED)))
def test_no_row_names_a_setting_the_code_dropped(name):
    assert name in CODE, (
        f"the page has a row for {name} but no top-level daemon module "
        f"reads it — the setting is gone; move the name to the Retired "
        f"appendix (prose) instead of keeping the row")


@pytest.mark.parametrize("name", sorted(
    n for n, v in READER_DEFAULTS.items() if v is not None))
def test_guard_env_default_matches_the_row(name):
    want = READER_DEFAULTS[name]
    cell = dict(ROWS)[name]
    try:
        got = float(cell)
    except ValueError:
        pytest.fail(f"{name}: row default {cell!r} is not a number; the "
                    f"code passes {want!r} — keep the cell the literal")
    assert got == float(want), (
        f"{name}: row says {cell!r}, code default is {want!r} — the reader "
        f"call site is the truth; fix the row (or the law it grew)")

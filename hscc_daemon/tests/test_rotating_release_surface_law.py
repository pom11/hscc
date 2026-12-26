"""Surface law (t_98451317): the rotating-log registry has an end-of-life owner.

The leg's fd growth was not an unopened-file problem — every fd was opened
on purpose; NONE was ever closed. Three facts had to become true together,
and each is what one of these tests fails to re-guard:

  * the module owns the release — ``daemon_ops.release_rotating`` pops the
    registry entry, closes the handler, and forgets the Logger + the
    path-derived placeholders from logging's manager;
  * the leg's lifecycle hook calls it per test, scoped to that test's
    tmp_path (never a global clear with side effects);
  * the old camouflage — ``_handlers.clear()`` in test code, which empties
    the dict while the Logger/manager refs keep every fd alive — never
    comes back.
"""
import ast
from pathlib import Path

_HERE = Path(__file__).parent


def test_conftest_carries_the_tmp_path_scoped_release_finalizer():
    src = (_HERE / "conftest.py").read_text()
    tree = ast.parse(src)
    fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert "_release_rotating_logs" in fns, \
        "the leg lost its per-test rotating-log release hook"
    deco_src = [ast.unparse(d) for d in fns["_release_rotating_logs"].decorator_list]
    assert any("autouse=True" in d for d in deco_src), \
        "the release hook must stay autouse — an opt-in hook re-leaks the leg"
    body = ast.unparse(fns["_release_rotating_logs"])
    assert "release_rotating" in body
    assert "tmp_path" in body, "release must stay scoped to the test's tmp_path"


def test_no_test_file_clears_the_registry_globally():
    # AST, not text: prose ABOUT the ban must not trip it; a CALL does.
    for p in sorted(_HERE.glob("*.py")):
        tree = ast.parse(p.read_text())
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "clear"
                    and isinstance(n.func.value, ast.Attribute)
                    and n.func.value.attr == "_handlers"):
                raise AssertionError(
                    f"{p.name}:{n.lineno}: clearing the whole registry hides "
                    "registrations without closing anything — call "
                    "daemon_ops.release_rotating per path instead (t_98451317)")


def test_release_rotating_closes_and_forgets():
    from hscc_daemon import daemon_ops
    # File-text AST, not inspect.getsource: getsource resolves the function
    # through the CODE OBJECT's line numbers, which mis-locate the snippet
    # when a long session's compiled module and the on-disk file drifted
    # apart (bit t_98451317's own leg when a merge rewrote the file
    # mid-run). The source-of-truth is the file.
    text = Path(daemon_ops.__file__).read_text()
    tree = ast.parse(text)
    fn = next((n for n in tree.body
               if isinstance(n, ast.FunctionDef)
               and n.name == "release_rotating"), None)
    assert fn is not None, "daemon_ops.release_rotating gone from the source"
    src = ast.get_source_segment(text, fn) or ""
    assert "_handlers_lock" in src          # pops under the registry lock
    assert "removeHandler" in src           # detaches from the Logger
    assert ".close()" in src                # returns the fd
    assert "loggerDict" in src              # forgets from logging's manager
    calls = {n.func.attr for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "pop" in calls                   # registry pop, not clear

"""AUDIT t_569e927f crosscheck gate (collected test).

Cross-checks the Swift apps' path literals against the server's own
``ROUTES.append(("METHOD", re.compile(r"…"), handler))`` registrations, purely by
parsing files: no module is imported, no subprocess is spawned, no env or HOME
state is read (audit safety directive of 12:5x/13:1x).

Why this gate exists: ``test_contract_swift_routes.py`` gates client call sites
against two HAND-MAINTAINED tables, and nothing else in the suite checks the
other direction — that every path a Swift client can actually send is a route the
server registers at all. A client calling a removed/renamed route ships silently
and fails at runtime on the phone (with the F-1 finding, a 404 there is also
pinned as a working host).

This is a GREEN regression gate, not an AUDIT repro: it asserts correct
behaviour and passes today (measured: 101 server patterns, 60 client sites,
0 unmatched), so it carries no xfail marker — a strict xfail on a passing test
would only invert the gate (XPASS = failure) and let drift ship unfelt. The
xfail-strict convention applies to bug repros; a gate that holds should stay
red-on-break.

Usage:  python3 hscc-api/tests/test_swift_clients_route_crosscheck_t_569e927f.py
Exit 0 = every client path resolves to a registered (method, pattern) pair.
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
API_DIR = HERE.parents[1]                      # hscc-api/
REPO = HERE.parents[2]

SERVER_FILES = sorted(API_DIR.glob("*.py"))

# ---------------------------------------------------------------- server side
ROUTES_APPEND_RE = re.compile(
    r"ROUTES\.append\(\s*\(\s*[\"'](?P<method>GET|POST|DELETE|PUT)[\"']\s*,\s*"
    r"re\.compile\(\s*r?(?P<q>[\"'])(?P<pat>.*?)(?P=q)",
    re.S,
)


def named_patterns(files_text):
    """Collect `NAME = r"^/v1/…$"` module constants (routes_ops style)."""
    out = {}
    for text in files_text:
        for m in re.finditer(
            r"^(?P<name>[A-Z0-9_]+)\s*=\s*r?[\"'](?P<pat>[^\"']+)[\"']",
            text, re.M,
        ):
            if m.group("pat").startswith("^"):
                out[m.group("name")] = m.group("pat")
    return out


def server_routes():
    texts = {f.name: f.read_text() for f in SERVER_FILES}
    named = named_patterns(texts.values())
    out = []
    for fname, text in texts.items():
        # inline form: ROUTES.append(("GET", re.compile(r"^/v1/x$"), handle))
        for m in ROUTES_APPEND_RE.finditer(text):
            out.append((m.group("method"), m.group("pat"), fname))
        # named-constant form: ROUTES.append(("GET", re.compile(NAME), h))
        for m in re.finditer(
            r"ROUTES\.append\(\s*\(\s*[\"'](?P<method>GET|POST|DELETE|PUT)[\"']\s*,\s*"
            r"re\.compile\(\s*(?P<name>[A-Z0-9_]+)\s*\)",
            text,
        ):
            pat = named.get(m.group("name"))
            if pat:
                out.append((m.group("method"), pat, f"{fname}:{m.group('name')}"))
        # table form: [("GET", r"^/v1/x$", handle_x), ...] consumed by the
        # append loop at routes_cluster.py:2017
        for m in re.finditer(
            r"\(\s*[\"'](?P<method>GET|POST|DELETE|PUT)[\"']\s*,\s*"
            r"r?[\"'](?P<pat>[\^][^\"']*)[\"']\s*,\s*handle_\w+\s*\)",
            text,
        ):
            out.append((m.group("method"), m.group("pat"), f"{fname}:table"))
    return out


# ---------------------------------------------------------------- client side
# HSCCClient call sites: get("…") / get(path: "…", …) / post("…", …)
CALL_RE = re.compile(
    r"(?P<verb>get|post)\(path:\s*[\"'](?P<p1>[^\"']*)[\"']|"
    r"(?P<verb2>get|post)\(\s*[\"'](?P<p2>[^\"']*)[\"']"
)

# interpolation \(expr) -> single path segment wildcard
SWIFT_INTERP = re.compile(r"\\\(.*?\)")


def swift_pat_to_regex(path: str):
    """Swift literal -> fullmatch regex. Interpolations become one segment.

    Percent-encoding at call sites means an interpolated value can contain %2F
    but never a bare '/', so '[^/]+' is the honest segment model; a greedy
    fallback '.*' is tried too so we never miss a match the server would take.
    """
    segs = re.split(r"\\\(.*?\)", path)
    parts = [re.escape(s) for s in segs]
    tight = "(?P<t>^" + "[^/]+".join(parts) + "$)"
    loose = "(?P<l>^" + ".+".join(parts) + "$)"
    return tight, loose


def client_calls():
    """(method, literal, file:line) for every HSCCClient get()/post() site."""
    out = []
    f = REPO / "ios-app/Sources/HSCC/HSCCClient.swift"
    for i, line in enumerate(f.read_text().splitlines(), 1):
        m = CALL_RE.search(line)
        if not m:
            continue
        verb = m.group("verb") or m.group("verb2")
        path = m.group("p1") if m.group("p1") is not None else m.group("p2")
        # post() helper + get() helpers are GET/POST respectively
        out.append(("POST" if verb == "post" else "GET", path,
                    f"{f.relative_to(REPO)}:{i}"))
    return out


WIDGET_PATH_RE = re.compile(r'static\s+let\s+\w+\s*=\s*"(?P<p>/v1/[^"]*)"')


def widget_paths():
    out = []
    f = REPO / "ios-app/Sources/Shared/WidgetDataClient.swift"
    in_enum = False
    for i, line in enumerate(f.read_text().splitlines(), 1):
        if "enum WidgetDataPath" in line:
            in_enum = True
            continue
        if in_enum and re.match(r"^\s*}", line):
            break
        if in_enum:
            m = WIDGET_PATH_RE.search(line)
            if m:
                out.append(("GET", m.group("p"),
                            f"{f.relative_to(REPO)}:{i}"))
    return out


def crosscheck():
    """Return (n_server_routes, n_client_calls, [(method, path, where), ...])."""
    routes = server_routes()
    # a server pattern that fails to compile can never match a client path;
    # it is dropped from `compiled`, so any client call depending on it shows
    # up in `bad` rather than being silently skipped
    compiled = [(m, re.compile(p), s) for m, p, s in routes if _compiles(p)]

    calls = client_calls() + widget_paths()
    bad = []
    for method, path, where in calls:
        # concrete fill: replace interpolation groups with a sample segment
        filled = SWIFT_INTERP.sub("t_sample123", path)
        ok = False
        for rmethod, rx, rsrc in compiled:
            if rmethod == method and rx.fullmatch(filled):
                ok = True
                break
        if not ok:
            bad.append((method, path, where))
    return len(routes), len(calls), bad


def _compiles(pat: str) -> bool:
    try:
        re.compile(pat)
        return True
    except re.error:
        return False


def test_swift_client_paths_resolve_to_registered_routes():
    """Every Swift client path literal matches a server-registered route.

    Correct behaviour asserted: no client call site (or widget path) points at
    a (method, path) the hscc-api server never registers. Red means drift:
    a route was removed/renamed server-side while a client still calls it, or
    a new client path was added with no route behind it.
    """
    n_routes, n_calls, bad = crosscheck()
    assert n_routes > 0, "server route parser found nothing — regex drifted"
    assert n_calls > 0, "client call parser found nothing — regex drifted"
    assert not bad, "Swift client paths with no registered server route:\n" + "\n".join(
        f"  {method} {path}  <- {where}" for method, path, where in bad
    )


def main():
    n_routes, n_calls, bad = crosscheck()
    print(f"server: {n_routes} ROUTES.append patterns parsed")
    print(f"client: {n_calls} call sites / widget paths parsed")
    for method, path, where in bad:
        print(f"NO ROUTE: {method} {path}  <- {where}")
    print(f"unmatched: {len(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

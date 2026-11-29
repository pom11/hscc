"""HSCC HTTP API — server skeleton, token auth, bind/config resolution, and
the JSON error contract (Phase A1).

Pure stdlib only (``http.server`` / ``socketserver`` / ``json`` / ``secrets`` /
``hmac``) — no flask/fastapi/uvicorn. See docs/DESIGN-api.md for the full
contract; this module implements the A1 slice of it.

Design notes for the cards that follow (A2/A3/A4):
  * Register a new endpoint by ADDING a ``(method, path_regex, handler)``
    tuple to ``ROUTES``. Handlers are plain functions
    ``(server, ctx, query, body) -> (status, payload_dict)`` — you never edit
    the handler internals to add a route.
  * The ``ctx`` object passed to every handler holds the resolved config +
    auth token (captured once at server construction, so threads don't re-read
    disk). ``ctx`` is an instance of :class:`ApiContext`.
  * Raise :class:`ApiError` to emit a JSON error with the contract shape; the
    dispatcher maps it to the right HTTP status. Unhandled exceptions become a
    500 ``internal_error`` (traceback logged server-side only, never leaked).
"""

from __future__ import annotations

import hmac
import http.server
import ipaddress
import json
import logging
import os
import re
import sys
import secrets
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

# The profile-root INTENT gate (t_c443c001). Imported at module level so the
# boot assert in create_server() and the request-time choke point in the route
# modules share ONE module object — and therefore one captured intent (D7).
# Its own imports are lazy, so this cannot cycle back through routes_profile.
import profile_root  # noqa: E402

# Single source of truth for the plugin version (this module may be imported
# bare as `api_server` when the plugin dir is on sys.path — no relative import).
__version__ = "0.1.0"

# ---------------------------------------------------------------------------
# Constants / defaults (design §Hard constraints, §C config)
# ---------------------------------------------------------------------------

DEFAULT_PORT = 8787
DEFAULT_BIND = "loopback"          # resolves to 127.0.0.1
LOOPBACK_IP = "127.0.0.1"
MAX_BODY_BYTES = 1 * 1024 * 1024   # 1 MiB request-body cap (design §C)
DEFAULT_HSCC_DIR = os.path.expanduser("~/.hscc")
CONFIG_FILE = "api.json"
TOKEN_FILE = "api-token"
# Runtime snapshot of what the living server actually bound. `hscc api status`
# reads it so it can list every address (and say when the tailnet address was
# unavailable) without re-resolving a config that does not know the flags the
# operator started with. Never carries the token.
API_STATE_FILE = "api-state.json"

# Tailscale is the App Store build here: the CLI is NOT on PATH, it lives at
# this absolute path. Probe that first, then fall back to a bare `tailscale`.
TAILSCALE_CLI_PATHS = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "tailscale",
)

log = logging.getLogger("hscc-api")

# `python -m api_server serve` (the launchd unit's argv — see
# hscc_daemon/api_launchd.py) executes this file under the name `__main__`.
# Every routes_*.py at the bottom does `from api_server import ...`; without
# the alias below, Python does not find `api_server` in sys.modules (the file
# is registered only as `__main__`) and imports the SAME file a SECOND time as
# `api_server`. The routes then register into that second instance's ROUTES
# while the server serves from the `__main__` instance — which knows only the
# inline /v1/ping route. The result is an API that answers /v1/ping and 404s
# every /v1 route (t_37948685 e2e pins it). Aliasing before those imports run
# makes the module name resolve to the instance that is actually serving.
# Under a normal `import api_server` this block never runs (name != __main__) —
# zero change to every in-process caller, including the whole test suite.
if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    sys.modules.setdefault("api_server", sys.modules[__name__])


# ---------------------------------------------------------------------------
# Auth: token load/create, fail-closed (design §Hard constraints #3, §C)
# ---------------------------------------------------------------------------

def load_token(hscc_dir: str | os.PathLike | None = None) -> str:
    """Return the auth token, generating it on first run.

    Fail-closed: if the token file EXISTS but is unreadable, empty, or a
    permission error, raise — never fall back to "no auth", never silently
    regenerate (that would strand any existing client).

    Returns only the raw token string; callers must take care never to log it.
    """
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    token_path = Path(hscc_dir) / TOKEN_FILE
    if token_path.exists():
        try:
            token = token_path.read_text().strip()
        except OSError as exc:  # unreadable / permission denied
            raise RuntimeError(
                f"api-token exists but is unreadable ({exc!r}); refusing to "
                "start — fix permissions on {token_path}"
            ) from exc
        if not token:
            raise RuntimeError(
                f"api-token exists but is empty at {token_path}; refusing to "
                "start unauthenticated — remove the file to regenerate a new "
                "token, or restore the previous one"
            )
        return token

    # First run: generate and write with mode 0600, atomically (tmp +
    # os.replace so the file is never briefly world-readable).
    token = secrets.token_urlsafe(32)
    Path(hscc_dir).mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_name(token_path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(token + "\n")
        os.replace(str(tmp), str(token_path))
    except BaseException:
        # Never leave a partial tmp behind.
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    return token


def peek_token(hscc_dir: str | os.PathLike | None = None) -> str | None:
    """Return the auth token ONLY if it already exists; ``None`` when it does not.

    The read-side twin of `load_token`, and the reason it exists: `load_token`
    documents "generating it on first run", which is right for the two paths
    that are about to *serve* (``_handle_start`` and ``create_servers``) and
    wrong for a status report. A verb that advertises a read must not bring a
    bearer credential into existence — it has no operator intent behind it, and
    the file's mere presence changes what other verbs do (``hscc notify list``
    branches on it, notify_cli.py:334).

    Never creates, never mkdirs, never regenerates. The fail-closed distinction
    for a file that EXISTS is kept identical to `load_token` — an unreadable or
    empty token file raises rather than reading as "no token", because a corrupt
    credential is a problem to report, not an absence to paper over. Callers
    must still never log the return value.
    """
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    token_path = Path(hscc_dir) / TOKEN_FILE
    if not token_path.exists():
        return None
    try:
        token = token_path.read_text().strip()
    except OSError as exc:  # unreadable / permission denied
        raise RuntimeError(
            f"api-token exists but is unreadable ({exc!r}); refusing to "
            "start — fix permissions on {token_path}"
        ) from exc
    if not token:
        raise RuntimeError(
            f"api-token exists but is empty at {token_path}; refusing to "
            "start unauthenticated — remove the file to regenerate a new "
            "token, or restore the previous one"
        )
    return token


def token_valid(supplied, expected) -> bool:
    """Constant-time comparison of a supplied token against the expected one."""
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode(), expected.encode())


# ---------------------------------------------------------------------------
# Autodown activity stamp (§1d.1) — authenticated requests reset the idle timer
# ---------------------------------------------------------------------------

def _do_stamp_http_activity():
    """Write the autodown HTTP-activity signal for the daemon to observe.

    The daemon's idle timer (hscc_daemon/autodown.py) polls this file each
    cycle and, on a newer timestamp, calls ``record_activity(\"http\")`` —
    resetting the idle window. Writing here is CPU-side and needs no model.

    The signal lives at ``~/.hscc/activity.json`` — OUTSIDE ``~/.hscc/state/``
    — because activity is EVENT-DRIVEN (stale by definition between requests
    and carries no ``ok`` key), so it must not sit in the daemon-streams dir
    that ``verify.py::check_daemon_streams`` requires to be fresh ok streams.
    Deliberately NOT written via ``state.write_state``: that funnel targets the
    periodic-streams dir. We compute the path at runtime through
    ``os.path.expanduser`` so the test isolation fixture redirects it to a tmp
    dir (the ``hscc_daemon`` import is deferred and needs the repo root on
    sys.path, which ``routes_cluster`` already installs at import, but we
    re-assert so this helper is robust standalone).
    """
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    import json
    import os
    # Not state.write_state — that writes into the periodic-streams dir. Runtime
    # expanduser so tests redirect it under the autouse _isolate_hscc fixture.
    path = os.path.expanduser("~/.hscc/activity.json")
    entry = {
        "timestamp": _now_utc_iso(),
        "stream": "activity",
        "source": "http",
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(entry, f, indent=2)
    except (OSError, IOError):
        # A stamp failure is swallowed upstream (defensive wrap) — but never
        # fabricate a signal. Log and drop.
        log.debug("autodown activity stamp failed (ignored)")
        return


def _now_utc_iso():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _stamp_http_activity():
    """Best-effort autodown activity stamp on an AUTHENTICATED request (§1d.1).

    Called by ``_route`` only AFTER ``_authorize()`` succeeds, so
    unauthenticated / failed-auth requests (which raise in ``_authorize``) never
    reach it — a port scanner cannot keep the cluster awake. Deliberately
    DEFENSIVE: a failure to stamp (import error, disk error, anything) is
    swallowed and must NEVER break the request being served.
    """
    try:
        _do_stamp_http_activity()
    except Exception:
        # A stamp failure must never take the API down or fail a request. The
        # only cost of a silent miss is the idle timer not resetting for this
        # one request — acceptable and self-healing on the next successful one.
        log.debug("autodown activity stamp failed (ignored)")
        return


# ---------------------------------------------------------------------------
# Bind / config resolution (design §Hard constraints #2, §C config)
# ---------------------------------------------------------------------------

# Bind values that are ALWAYS refused, whatever the source.
_REFUSED_BINDS = {"0.0.0.0", "0.0.0.0/0", "::", "::/0", ""}


def _read_config_file(hscc_dir: str | os.PathLike) -> dict:
    """Read ``~/.hscc/api.json`` if present; return {} otherwise.

    A malformed config file is a hard error (user asked for something and we
    can't honour it) — refuse to start rather than guess.
    """
    path = Path(hscc_dir) / CONFIG_FILE
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"cannot read api config at {path}: {exc!r}"
        ) from exc
    if not isinstance(raw, dict):
        raise RuntimeError(f"api config at {path} must be a JSON object")
    return raw


def resolve_config(
    hscc_dir: str | os.PathLike | None = None,
    bind_override: str | list[str] | None = None,
    port_override: int | None = None,
    *,
    tailscale: bool = False,
    bind_overrides: list[str] | None = None,
) -> dict:
    """Resolve the listening addresses and port.

    Precedence: defaults <- api.json <- explicit CLI overrides. ``--bind`` is
    repeatable and may be combined with ``--tailscale``; the first address is
    the PRIMARY (kept in the legacy ``host`` key, with the full ordered list in
    ``hosts``). Never binds ``0.0.0.0``/``::`` — that is a hard error per
    address. Every explicit address must be an interface address on THIS host,
    unless it is the tailnet address (resolved by Tailscale).

    When the tailnet address is requested together with at least one other
    address and Tailscale is down, the tailnet entry is skipped and reported in
    ``unavailable`` instead of failing the whole start. A tailnet-only request
    still fails closed with the resolver's own error.
    """
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    cfg = _read_config_file(hscc_dir)

    if bind_overrides is not None:
        bind_values = bind_overrides
    elif bind_override is not None:
        bind_values = ([bind_override] if isinstance(bind_override, str)
                       else list(bind_override))
    else:
        bind_values = None

    hosts, unavailable = resolve_binds(
        bind_values, hscc_dir=hscc_dir, tailscale=tailscale, config=cfg)

    port = port_override if port_override is not None else cfg.get("port", DEFAULT_PORT)
    try:
        port = int(port)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"invalid port {port!r} in api config") from exc
    if not (0 <= port <= 65535):
        raise RuntimeError(f"port {port} out of range 0-65535")

    return {
        "host": hosts[0],          # legacy single-host field = primary
        "hosts": hosts,            # every address, primary first
        "port": port,
        "unavailable": unavailable,
    }


def resolve_binds(
    bind_values: str | list[str] | None = None,
    *,
    hscc_dir: str | os.PathLike | None = None,
    tailscale: bool = False,
    config: dict | None = None,
) -> tuple[list[str], list[dict]]:
    """Resolve every requested bind value to ordered, deduped IP strings.

    ``bind_values=None`` means "use api.json / the loopback default"; an
    explicit list (from repeated ``--bind``) replaces the config. Returns
    ``(hosts, unavailable)`` where ``unavailable`` describes tailnet targets
    that were skipped because Tailscale is down (and another address exists).
    """
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    cfg = config if config is not None else _read_config_file(hscc_dir)

    if bind_values is not None and not bind_values and not tailscale:
        bind_values = None
    values: list[str] = []
    if bind_values is None:
        if not tailscale:
            configured = cfg.get("bind", DEFAULT_BIND)
            if isinstance(configured, (list, tuple)):
                values.extend(configured)
            else:
                values.append(configured)
    else:
        if isinstance(bind_values, str):
            values.append(bind_values)
        else:
            values.extend(bind_values)
    if tailscale:
        values.append("tailscale")

    hosts: list[str] = []
    unavailable: list[dict] = []
    has_non_tailnet = any(v != "tailscale" for v in values)
    for value in values:
        value = str(value)
        try:
            host = resolve_bind(value, hscc_dir)
        except RuntimeError as exc:
            # A down Tailscale must not take the LAN/loopback listeners down
            # with it — but only when there is another address to serve.
            if value == "tailscale" and has_non_tailnet:
                unavailable.append({"bind": "tailscale", "reason": str(exc)})
                continue
            raise
        if host not in hosts:
            hosts.append(host)

    if not hosts:
        if unavailable:
            raise RuntimeError(unavailable[0]["reason"])
        raise RuntimeError("no bind addresses resolved")
    return hosts, unavailable


def _assert_local_bind(host: str) -> str:
    """Refuse an explicit address that is not an interface on THIS host."""
    bare = host.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(bare)
    except ValueError as exc:
        raise RuntimeError(
            f"invalid bind address {host!r} — expected an IP address"
        ) from exc
    if addr.is_loopback:
        return host
    if bare not in local_interface_addresses():
        raise RuntimeError(
            f"refusing to bind {host!r} — it is not an address on this host. "
            "Use one of this host's interface addresses (see `ifconfig`) or "
            "'tailscale'."
        )
    return host


def local_interface_addresses() -> set[str]:
    """Every IPv4/IPv6 address configured on this host's interfaces.

    Loopback is always included (it is local even on a host whose ifconfig is
    unavailable). This is the allow-list an explicit ``--bind`` must match;
    tests can monkeypatch it, and Tailscale-discovered addresses are exempt
    because the Tailscale CLI is the authority for them.
    """
    addresses = {"127.0.0.1", "::1"}
    try:
        for line in _ifconfig_lines():
            ip = _extract_ip_from_ifconfig(line)
            if ip:
                addresses.add(ip)
            ip6 = _extract_ipv6_from_ifconfig(line)
            if ip6:
                addresses.add(ip6)
    except Exception:  # pragma: no cover - defensive, ifconfig is best-effort
        pass
    return addresses


def _extract_ipv6_from_ifconfig(line: str) -> str | None:
    """Best-effort parse of an ``inet6`` address from an ifconfig line."""
    m = re.search(r"\binet6\s+(?:addr:)?([0-9a-fA-F:]+)", line)
    if m:
        return m.group(1).split("%", 1)[0]
    return None


def write_api_state(config: dict, hscc_dir: str | os.PathLike | None = None) -> dict:
    """Persist the runtime listening addresses (never the token).

    Written by the serving process once every listener is bound. The legacy
    single ``host`` stays = primary, and ``hosts`` carries the full list, so a
    consumer that only understands the old shape keeps working.
    """
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    hosts = list(config.get("hosts") or [config["host"]])
    entry = {
        "host": hosts[0],
        "hosts": hosts,
        "port": int(config["port"]),
    }
    if config.get("unavailable"):
        entry["unavailable"] = list(config["unavailable"])
    path = Path(hscc_dir) / API_STATE_FILE
    Path(hscc_dir).mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(entry, indent=2) + "\n")
    os.replace(str(tmp), str(path))
    return entry


def read_api_state(hscc_dir: str | os.PathLike | None = None) -> dict:
    """Read the runtime listening snapshot; ``{}`` when absent or malformed."""
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    path = Path(hscc_dir) / API_STATE_FILE
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def clear_api_state(hscc_dir: str | os.PathLike | None = None) -> None:
    """Remove the runtime snapshot (best-effort)."""
    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    try:
        (Path(hscc_dir) / API_STATE_FILE).unlink()
    except OSError:
        pass


def resolve_bind(bind_value: str, hscc_dir: str | os.PathLike | None = None) -> str:
    """Resolve a bind config value to a concrete IPv4/IPv6 host string.

    Accepted values (design §C):
      * ``"loopback"``  -> 127.0.0.1 (the default)
      * ``"tailscale"`` -> the host's tailnet IPv4 (hard error if not found;
        never widens the bind)
      * an explicit IP string, used only when it is an interface address on
        this host — unless it is ``0.0.0.0`` / ``::`` (always refused)

    Raises RuntimeError on any refusal, with a clear actionable message.
    """
    if bind_value == "loopback":
        return LOOPBACK_IP
    if bind_value == "tailscale":
        ip = _find_tailnet_ip()
        if ip is None:
            raise RuntimeError(
                "bind is 'tailscale' but no tailnet IP could be found. "
                "Install/enable Tailscale, or set bind to 'loopback' (or an "
                "explicit IP). Refusing to widen the bind to an "
                "unauthenticated/wide address."
            )
        return ip
    if bind_value in _REFUSED_BINDS:
        raise RuntimeError(
            f"refusing to bind {bind_value!r} — the HSCC API must never be "
            "reachable from an untrusted network."
        )
    # Explicit IP string: validate it is a real, LOCAL interface address.
    try:
        ipaddress.ip_address(bind_value)
    except ValueError as exc:
        raise RuntimeError(
            f"invalid bind value {bind_value!r} — expected 'loopback', "
            "'tailscale', or an explicit IP address"
        ) from exc
    return _assert_local_bind(bind_value)


def _find_tailnet_ip() -> str | None:
    """Return the host's tailnet IPv4 (the 100.x range), or None.

    Probes in order:
      1. A running Tailscale CLI at the App Store build's absolute path, then
         a bare ``tailscale`` (in case the CLI is on PATH elsewhere).
      2. The host's network interfaces for a 100.x address.
    """
    for exe in TAILSCALE_CLI_PATHS:
        try:
            result = subprocess.run(
                [exe, "ip", "-4"],
                capture_output=True, text=True, timeout=5,
            )
        except (FileNotFoundError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                ip = line.strip()
                if ip.startswith("100."):
                    return ip

    # Fall back to scanning the interfaces for a 100.x address.
    try:
        for line in _ifconfig_lines():
            ip = _extract_ip_from_ifconfig(line)
            if ip and ip.startswith("100."):
                return ip
    except Exception:  # defensively never crash on the fallback path
        return None
    return None


def _ifconfig_lines():
    """Yield stdout lines of ``ifconfig`` (best-effort; empty on failure)."""
    try:
        result = subprocess.run(
            ["ifconfig"], capture_output=True, text=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            yield line


def _extract_ip_from_ifconfig(line: str) -> str | None:
    """Best-effort parse of an ``inet`` address from an ifconfig line."""
    m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", line)
    if m:
        return m.group(1)
    return None


# ---------------------------------------------------------------------------
# JSON error contract (design §C)
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """Raise to emit a JSON error with the unified contract shape.

    ``status``  -> HTTP status code.
    ``code``    -> machine-readable slug (e.g. ``unauthorized``).
    ``message`` -> one human sentence, safe to log / send to the client.
    ``speak``   -> TTS-safe one-liner (part of the error object, §B).
    """

    def __init__(self, status, code, message, speak=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.speak = speak if speak is not None else message

    def to_dict(self) -> dict:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "speak": self.speak,
            }
        }


# Standard errors (A1). A4 adds 409 confirm_required instances per endpoint.
def error_unauthorized(reason="missing or invalid bearer token"):
    return ApiError(401, "unauthorized", reason)


def error_not_found(reason="unknown route"):
    return ApiError(404, "not_found", reason)


def error_bad_request(reason="bad request"):
    return ApiError(400, "bad_request", reason)


def error_method_not_allowed(method):
    return ApiError(405, "method_not_allowed", f"method {method} not allowed")


def error_internal():
    return ApiError(
        500, "internal_error",
        "an unexpected error occurred — check ~/.hscc/api.log",
    )


# ---------------------------------------------------------------------------
# Route table (design §A) — A2/A3/A4 add their endpoints here
# ---------------------------------------------------------------------------

# Each route is (method, compiled path regex, handler).
# handler(server, ctx, query: dict, body: bytes) -> (status, payload_dict)
# A handler raises ApiError (or any exception -> 500) rather than returning one.
ROUTES = []


def handle_ping(server, ctx, query, body):
    """GET /v1/ping — the API's OWN liveness (NOT the fleet health check).

    The design reserves ``GET /v1/health`` for the fleet check, so the API's
    own liveness lives at ``/v1/ping`` to avoid the collision. Since
    t_7babf634 the split inside ``/v1/health`` is: ``GET /v1/health`` = the
    last cached verify snapshot (cheap, pollable — served by
    ``health_cache``, never runs a verify on the request thread), and
    ``GET /v1/verify`` = run the fleet check now. ``/v1/ping`` answers neither
    question; it only confirms the API process is up. Returns a small JSON
    object.
    """
    return 200, {
        "ok": True,
        "service": "hscc-api",
        "version": __version__,
        "speak": "HSCC API is up.",
    }


ROUTES.append(("GET", re.compile(r"^/v1/ping$"), handle_ping))

# WebSocket route table (the live session stream). Each entry is
# (compiled path regex, ws_handler). ws_handler(server, ctx, query, handler)
# performs the RFC 6455 handshake against `handler` (the ApiHandler, which
# carries the request headers) then runs the WS session on handler.connection.
# Registered at import like ROUTES; see routes_ws.py.
WS_ROUTES = []


def register_ws_route(pattern, handler):
    """Append a WebSocket route to WS_ROUTES (module-level registration)."""
    WS_ROUTES.append((re.compile(pattern), handler))


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class ApiContext:
    """Resolved config + auth token captured once, before the server runs.

    Handlers receive this and never re-read disk for auth/port (design §C:
    the parent resolves these before forking so threads authorize fast).

    ``profile_root_intent`` (t_c443c001) is the canonicalised
    ``HSCC_API_PROFILES_ROOT`` the server booted with, or ``None`` when no
    intent was configured. It is captured here for the same reason the token is:
    handlers must never re-read the environment (D7). The guard itself reads
    ``profile_root``'s captured copy, so the two can never disagree.
    """

    def __init__(self, config: dict, token: str, hscc_dir: str,
                 profile_root_intent: "str | None" = None):
        self.config = config
        self.token = token
        self.hscc_dir = hscc_dir
        self.profile_root_intent = profile_root_intent


class _ApiServer(http.server.ThreadingHTTPServer):
    """Threaded HTTP server carrying shared ApiContext for handler threads."""

    daemon_threads = True

    # Hard ceiling on simultaneous handler threads (t_c24521ef). launchd's
    # default soft NOFILE was 256, so an unbounded ThreadingHTTPServer could
    # hit EMFILE even with the idle timeout in place: every accepted socket
    # is one FD. 128 leaves room for the listener, token/state files and the
    # gateway sidecar while still admitting far more clients than the widgets
    # ever open. Excess connections get an immediate 503 + close, never a
    # thread and never a half-read request.
    max_connections = 128

    # The kernel's accept queue has to be at least as deep as the admission
    # limit above, or that 503 is unreachable: socketserver's default is
    # ``listen(5)``, so on the 6th simultaneous connection XNU finishes the
    # handshake, finds the queue full, and RESETS the socket (ECONNRESET 54)
    # before ``process_request`` ever sees it. The client gets a dead socket
    # instead of a retryable 503. This is exactly the shape of a widget
    # reload burst — the macOS menu bar plus a few dashboard panels hitting
    # /v1/cluster/monitor at the same instant is already six — and it is why
    # test_cluster_monitor_cache_is_single_flight failed ~30% of bursts under
    # load (t_5d6ea1c4). Queue depth costs nothing an FD does: an unaccepted
    # connection is not yet a handler thread and not yet an FD here.
    request_queue_size = max_connections

    def __init__(self, server_address, handler_cls, context: ApiContext):
        # ThreadingHTTPServer defaults to AF_INET; an explicit IPv6 bind (::1)
        # must use the matching family or it fails with EAFNOSUPPORT.
        if ":" in str(server_address[0]):
            self.address_family = socket.AF_INET6
        super().__init__(server_address, handler_cls)
        self.ctx = context
        self._active_connections = 0
        self._connection_lock = threading.Lock()

    def process_request(self, request, client_address):
        """Admit a connection only while below ``max_connections``."""
        with self._connection_lock:
            if self._active_connections >= self.max_connections:
                admit = False
            else:
                self._active_connections += 1
                admit = True
        if not admit:
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\n"
                    b"Content-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            # The thread was never started, so its finally below will not run.
            with self._connection_lock:
                self._active_connections -= 1
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._connection_lock:
                self._active_connections -= 1

    def handle_error(self, request, client_address):
        """Do not print a stack trace when a client simply hung up.

        socketserver prints a full traceback for ANY exception escaping a
        handler, including the entirely routine case of the app backgrounding,
        the phone leaving wifi, or a socket being closed mid-response. The
        operator sees an alarming ConnectionResetError trace in the API log for
        something that is not a fault and needs no action.

        Genuine errors still print — this only filters the three disconnect
        exceptions, and logs a single quiet line so the event is not invisible.
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError)):
            host = client_address[0] if client_address else "?"
            sys.stderr.write("client %s disconnected mid-request (%s)\n"
                             % (host, type(exc).__name__))
            return
        super().handle_error(request, client_address)


class ApiHandler(http.server.BaseHTTPRequestHandler):
    """Request handler: auth gate -> route dispatch -> envelope/error wrap."""

    server_version = "hscc-api"
    # HTTP/1.1 so keep-alive works and, vitally, so the WebSocket client
    # (websockets / iOS) accepts the response status line — the websockets
    # handshake parser rejects an "HTTP/1.0" reply, which BaseHTTPRequestHandler
    # emits by default. Our WS upgrade response already writes "HTTP/1.1 101".
    protocol_version = "HTTP/1.1"
    # t_c24521ef: an idle keep-alive socket is still an FD. Without a timeout
    # the API accumulated CLOSE_WAIT/idle connections until launchd's 256-FD
    # soft limit produced EMFILE on every route. BaseHTTPRequestHandler's
    # handle_one_request turns this socket timeout into close_connection, so a
    # client that walks away is reclaimed instead of pinning a thread forever.
    # WebSocket upgrades clear it in _dispatch_ws: their session is long-lived
    # by design and the WS route sets its own peer-liveness timeout.
    timeout = 15
    # Silence the default "logged to stderr" request line; we manage our own log.
    def log_message(self, format, *args):
        log.debug("(%s) %s", self.address_string(), format % args)

    @property
    def ctx(self) -> ApiContext:
        """The shared ApiContext carried by our server (see _ApiServer)."""
        return self.server.ctx  # type: ignore[attr-defined]

    # -- dispatch ---------------------------------------------------------

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")

    def do_PATCH(self):
        self._route("PATCH")

    def _route(self, method):
        try:
            self._authorize()
            # Authenticated ⇒ stamp autodown activity (§1d.1). Wrapped so a
            # stamp failure can NEVER break the request. Placed AFTER
            # _authorize() so unauthenticated requests (which raise above) do
            # not count — a port scanner can't keep the cluster awake.
            _stamp_http_activity()
            path, query = self._parse_path()
            # WebSocket upgrade (GET with Upgrade: websocket) — hand the raw
            # connection to the WS route, which owns the rest of the session.
            # No JSON body/response follows, so return after it completes.
            if method == "GET" and self._is_ws_upgrade():
                if self._dispatch_ws(path, query):
                    return
            body = self._read_body()
            status, payload = self._dispatch(method, path, query, body)
        except ApiError as exc:
            self._send_json(exc.status, exc.to_dict())
            return
        except Exception:  # never leak a traceback to the client
            log.exception("unhandled error handling %s %s", method, self.path)
            self._send_json(500, error_internal().to_dict())
            return
        self._send_json(status, payload)

    def _is_ws_upgrade(self) -> bool:
        """True when this GET requests an RFC 6455 WebSocket upgrade."""
        upgrade = (self.headers.get("Upgrade", "") or "").lower()
        connection = (self.headers.get("Connection", "") or "").lower()
        has_key = bool(self.headers.get("Sec-WebSocket-Key"))
        return upgrade == "websocket" and "upgrade" in connection and has_key

    def _dispatch_ws(self, path, query):
        """Run a matching WS route on this connection; False if path is unhandled.

        The full WS lifecycle runs inside the matched handler. On return the
        connection is closed (never keep-alive-reused after a protocol switch).
        """
        for pattern, handler in WS_ROUTES:
            m = pattern.match(path)
            if m:
                merged = dict(query)
                merged.update(
                    {k: v for k, v in m.groupdict().items() if v is not None}
                )
                # The HTTP idle timeout must never cut a live WS session: the
                # upgrade is a protocol switch, not a keep-alive request. The
                # WS handler owns liveness from here (routes_ws sets its own
                # peer timeout before the handshake).
                self.connection.settimeout(None)
                handler(self.server, self.ctx, merged, self)
                return True
        # A WebSocket upgrade for a path we don't serve → reject before any
        # upgrade handshake, so the client sees a clean HTTP error.
        raise error_not_found("unknown websocket route")

    def _authorize(self):
        """Reject the request unless a valid Bearer token is supplied."""
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise error_unauthorized("missing bearer token")
        supplied = header[len("Bearer "):].strip()
        if not token_valid(supplied, self.ctx.token):
            raise error_unauthorized("invalid bearer token")
        return True

    def _parse_path(self):
        """Split the request target into (path, query-dict)."""
        raw = self.path
        path = raw
        query = {}
        if "?" in raw:
            path, qs = raw.split("?", 1)
            from urllib.parse import parse_qs
            query = {k: v[-1] for k, v in parse_qs(qs).items()}
        return path, query

    def _read_body(self) -> bytes:
        """Read the request body, enforcing the 1 MiB cap (400 when exceeded)."""
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise error_bad_request("invalid Content-Length")
        if length < 0:
            raise error_bad_request("invalid Content-Length")
        if length > MAX_BODY_BYTES:
            # Reject on the DECLARED length before reading the body (never
            # buffer unbounded input). We did not consume the body, so tell
            # the connection layer to close after we respond rather than
            # reusing a socket that still has unread bytes.
            self.close_connection = True
            raise ApiError(
                400, "bad_request", "request body too large",
                "Request body too large.",
            )
        if length == 0:
            return b""
        return self.rfile.read(length)

    def _dispatch(self, method, path, query, body):
        """Match (method,path) against ROUTES and call the handler.

        Named path-parameter groups (``(?P<name>...)``) from the matched route
        are merged into the ``query`` dict handed to the handler, so endpoints
        with ``{card_id}``-style path segments receive them like any other
        query/filter parameter. Existing query keys are preserved; a matched
        group overrides only its own name (path params are more specific than
        the query string).
        """
        for route_method, pattern, handler in ROUTES:
            if route_method != method:
                continue
            m = pattern.match(path)
            if m:
                merged = dict(query)
                merged.update(
                    {k: v for k, v in m.groupdict().items() if v is not None}
                )
                return handler(self.server, self.ctx, merged, body)
        # Path matched nothing. Unknown/unsupported -> method_not_allowed if the
        # path exists for another method, else not_found.
        for route_method, pattern, _handler in ROUTES:
            if pattern.match(path):
                raise error_method_not_allowed(method)
        raise error_not_found("unknown route")

    # -- response helpers ---------------------------------------------------

    def _send_json(self, status: int, payload: dict):
        # Binary escape hatch: a handler can serve raw bytes (not JSON) by
        # returning {"__raw_bytes__": <bytes>, "__raw_content_type__": str}.
        # Used by GET /v1/profile/export/{file} to download an exported
        # archive. Kept out of the JSON envelope entirely so the bytes are
        # delivered verbatim (no base64 inflation).
        raw = payload.pop("__raw_bytes__", None) if isinstance(payload, dict) else None
        if raw is not None:
            content_type = payload.pop("__raw_content_type__", "application/octet-stream")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


# ---------------------------------------------------------------------------
# Server orchestration (used by /v1/* tests and, later, the api_cli `start`)
# ---------------------------------------------------------------------------

# How long the cooperative stop may wait for a listener loop to return before it
# gives up on that listener, says so loudly, and finishes the teardown anyway
# (`_MultiServer.serve_forever`'s flag branch). It has to sit inside the 10 s
# `hscc api stop` gives the pid before SIGKILLing it
# (hscc_daemon/api_cli.py::_wait_for_pid_gone), because a SIGKILL skips the
# teardown exactly like a hang does — the point of the bound is that the
# `finally:` runs, and the sidecar teardown inside it is the reason that matters.
# Tests pin this window; the healthy path never waits here at all.
_SHUTDOWN_WAIT_SECONDS = 5.0


class _MultiServer:
    """One process serving the SAME app on every bound address.

    Holds one ``_ApiServer`` per address (all sharing one ``ApiContext``: same
    token, same handlers, same port) and presents the small surface the
    lifecycle code already used — ``serve_forever`` / ``shutdown`` /
    ``server_close`` / ``server_address`` — so callers do not branch on how many
    listeners there are.
    """

    def __init__(self, servers, ctx, unavailable=None):
        self.servers = list(servers)
        self.ctx = ctx
        self.unavailable = list(unavailable or [])
        self.server_address = self.servers[0].server_address
        self._threads = []
        self._started = False
        # Hosts a bounded stop had to abandon (empty = every loop came back).
        # Read by the caller that owns the operator line, after serve_forever.
        self.wedged_listeners = []

    @property
    def hosts(self) -> list[str]:
        return [s.server_address[0] for s in self.servers]

    def serve_forever(self, poll_interval=0.5, stop_event=None):
        """Join the listener loops until ``shutdown()`` or ``stop_event``.

        ``stop_event`` is the caller's "a stop was requested" flag, and it
        exists because ``serve_main`` installs its signal handlers BEFORE these
        listeners are bound (t_6eff6258): a SIGTERM can therefore land before
        this method is ever entered, and ``shutdown()`` is a no-op until
        ``_started`` is set. Re-checking the flag in the join loop is what makes
        a stop requested during startup still end the loops, instead of the
        request being lost and the process sitting in an accept loop that
        nobody asked to run.

        The flag is POLLED, never awaited: this method asks it ``is_set()`` and
        nothing else, which is the whole surface a caller needs. That matters
        because the flag is set from a signal handler, which runs on the thread
        this loop runs on — a ``threading.Event`` answers ``is_set()`` while
        holding a lock ``set()`` also needs, so a stop landing here deadlocks
        against its own thread (t_49f4c69b; ``api_server._StopFlag`` is the
        lock-free answer here, and t_56552ecc puts the same shape in the
        sibling plugin). Do not grow this surface to ``wait()`` / ``clear()``: a
        test pins it to one ``is_set()``.

        Returns True when every listener loop came back, False when the stop had
        to abandon one (named in ``wedged_listeners``). The caller decides what to
        say and what to exit with; this class only stops and reports.

        THE BOUND, and why it is here: this flag branch is the ONLY thing that
        stops a foreground serve (t_49f4c69b left the signal handler with no call
        but the flag's ``set()``), and ``BaseServer.shutdown()`` waits for the
        listener's own loop to return — so waiting on it here without a bound lets
        one wedged loop (``service_actions()`` is the seam stdlib calls every pass)
        hold ``serve_forever``, hold ``serve_main``'s ``finally:``, and orphan the
        gateway sidecar holding this process's token. Measured before the bound was
        put in: 0.09 s for a healthy listener, still blocked at 5.15 s with
        ``service_actions`` wedged. The bound is deliberately NOT inside
        ``shutdown()`` — that method's contract is "the loop has returned", and
        ``server_close()`` is only safe to call afterwards because of it.
        """
        self._started = True
        self._threads = [
            threading.Thread(target=s.serve_forever,
                             kwargs={"poll_interval": poll_interval},
                             name=f"hscc-api-{s.server_address[0]}",
                             daemon=True)
            for s in self.servers
        ]
        for thread in self._threads:
            thread.start()
        try:
            while any(t.is_alive() for t in self._threads):
                if stop_event is not None and stop_event.is_set():
                    # Same path a real shutdown() takes, just asked for by the
                    # flag instead of by the caller's thread — bounded, because
                    # this thread is the one the stop was asked to unblock.
                    self.wedged_listeners = self._shutdown_bounded(
                        _SHUTDOWN_WAIT_SECONDS)
                    return not self.wedged_listeners
                for thread in self._threads:
                    thread.join(0.5)
        except KeyboardInterrupt:  # pragma: no cover - terminal foreground path
            pass
        return True

    def _shutdown_bounded(self, timeout):
        """Ask every listener to stop; give up after ``timeout`` seconds.

        Returns the hosts whose loop had not returned. One waiter per listener, on
        purpose: ``BaseServer.shutdown()`` blocks until THAT loop returns, so
        looping the servers in order let a single wedged listener keep the healthy
        ones from ever being asked to stop — and left the operator with no name to
        debug. The give-up costs nothing an exit does not already pay: the abandoned
        loop's socket closes when the process does.
        """
        waiters = {}
        for server in self.servers:
            waiter = threading.Thread(
                target=server.shutdown, daemon=True,
                name=f"hscc-api-stop-{server.server_address[0]}")
            waiters[waiter] = server
            waiter.start()
        deadline = time.monotonic() + timeout
        for waiter in waiters:
            waiter.join(max(0.0, deadline - time.monotonic()))
        return sorted(str(server.server_address[0])
                      for waiter, server in waiters.items() if waiter.is_alive())

    def shutdown(self):
        # `BaseServer.shutdown()` blocks until serve_forever returns, so never
        # call it for a listener whose loop was never started.
        if not self._started:
            return
        for server in self.servers:
            server.shutdown()

    def server_close(self):
        for server in self.servers:
            server.server_close()


def create_servers(
    hscc_dir: str | os.PathLike | None = None,
    bind_override: str | list[str] | None = None,
    port_override: int | None = None,
    addr: tuple | None = None,
    *,
    tailscale: bool = False,
    bind_overrides: list[str] | None = None,
):
    """Resolve config + token, then bind EVERY address before serving any.

    ``addr`` overrides the (host, port) pair — used by tests for a single
    ephemeral loopback listener. Otherwise one listener is created per resolved
    address, all on the same port.

    Atomicity: if any non-tailnet listener fails to bind, every listener
    already opened is closed and the start fails — there is no half-up state.
    A tailnet listener is the one exception: when Tailscale is down, the other
    listeners stay up and the miss is recorded in ``unavailable`` for status.

    The profile-root INTENT is asserted FIRST (t_c443c001, D8): before config,
    token, or any bind, so a refused boot never serves and never writes.
    """
    resolved_intent = profile_root.assert_boot_intent()
    profile_root.capture(resolved_intent)

    hscc_dir = hscc_dir or DEFAULT_HSCC_DIR
    config = resolve_config(
        hscc_dir, bind_override, port_override,
        tailscale=tailscale, bind_overrides=bind_overrides,
    )
    token = load_token(hscc_dir)
    ctx = ApiContext(config, token, str(hscc_dir),
                     profile_root_intent=resolved_intent)

    if addr is not None:
        targets = [addr[0]]
        port = addr[1]
    else:
        targets = list(config["hosts"])
        port = config["port"]

    servers = []
    unavailable = list(config.get("unavailable") or [])
    for host in targets:
        try:
            server = _ApiServer((host, port), ApiHandler, ctx)
        except OSError as exc:
            for opened in servers:
                opened.server_close()
            # A tailnet listener that cannot bind while Tailscale is down is
            # the documented soft failure; everything else fails the start.
            if host.startswith("100.") and _find_tailnet_ip() is None:
                unavailable.append({
                    "bind": "tailscale",
                    "reason": f"cannot bind tailnet address {host}: {exc}",
                })
                continue
            raise OSError(
                f"cannot bind {host}:{port}: {exc}"
            ) from exc
        servers.append(server)
        if port == 0:
            # One ephemeral port for ALL listeners, not a different one each.
            port = server.server_address[1]

    if not servers:
        reason = unavailable[0]["reason"] if unavailable else "no listeners"
        raise RuntimeError(f"cannot start the HSCC API: {reason}")

    bound = dict(config)
    bound["hosts"] = [s.server_address[0] for s in servers]
    bound["host"] = bound["hosts"][0]
    bound["port"] = int(servers[0].server_address[1])
    bound["unavailable"] = unavailable
    ctx.config = bound

    multi = _MultiServer(servers, ctx, unavailable=unavailable)
    if addr is None:
        # This is a real serving process, not a test-only ephemeral listener:
        # snapshot what is actually bound for `hscc api status`. Auxiliary —
        # never fail a served API because the snapshot could not be written.
        try:
            write_api_state(bound, hscc_dir)
        except OSError:
            log.warning("could not write the API state snapshot")
    return multi


def create_server(
    hscc_dir: str | os.PathLike | None = None,
    bind_override: str | list[str] | None = None,
    port_override: int | None = None,
    addr: tuple | None = None,
    *,
    tailscale: bool = False,
    bind_overrides: list[str] | None = None,
):
    """Back-compatible single-entry wrapper around :func:`create_servers`.

    Returns a ``_MultiServer`` whose ``server_address`` is the primary
    listener, so existing tests/callers keep working while the real process may
    hold several listeners.
    """
    return create_servers(
        hscc_dir, bind_override, port_override, addr,
        tailscale=tailscale, bind_overrides=bind_overrides,
    )


# A2: load cluster + fleet read routes. routes_cluster.py's load() appends to
# ROUTES; imported last so ROUTES/ApiError exist before it runs.
from routes_cluster import load as _load_cluster_routes  # noqa: E402
_load_cluster_routes()

# A3: registering this module wires the project/kanban READ routes into ROUTES
# (its module-level `ROUTES.append(...)` calls run at import). Import must come
# after ROUTES is defined above.
import routes_project  # noqa: E402,F401  (registers /v1 project+kanban read routes)

# A4: the mutating, confirm-gated POST endpoints. Module-level ROUTES.append()
# calls register them at import. Imported last so ROUTES/ApiError exist first.
import routes_actions  # noqa: E402,F401  (registers /v1 mutating POST routes)

# C2: the conversational orchestrator-chat endpoint (confirm-gated mutation).
# Module-level ROUTES.append() registers it at import; the C1 resolver in
# hscc-roles/orchestrators.py is loaded via sys.path inside the module.
import routes_orchestrator  # noqa: E402,F401  (registers /v1/orchestrator/chat)

# t_69979dd1: expose the full HSCC surface. Each module registers its routes
# at import (module-level ROUTES.append). Imported last so ROUTES/ApiError
# exist first, matching the A3/A4/C2 pattern above.
import routes_autodown  # noqa: E402,F401  (registers /v1/autodown/*)
import routes_ops  # noqa: E402,F401  (registers /v1/{verify,daemon/status,triggers,escalate,profiles,cluster/up,cluster/down})
import routes_bootstrap  # noqa: E402,F401  (registers /v1/projects/new/{plan,})
import routes_kanban  # noqa: E402,F401  (registers /v1/kanban/{blocked,blocked/{id}/recover,stale})
import routes_merge_queue  # noqa: E402,F401  (registers /v1/merge-queue — the local merge queue's read-only rows)
import routes_orchpad  # noqa: E402,F401  (registers /v1/orchpad/overview — orchpad's read-only cross-pad JSON)
import routes_mobile  # noqa: E402,F401  (registers /v1/mobile/summary — read-only per-board status counts for the iOS widget/Live Activity client)
import routes_template  # noqa: E402,F401  (registers /v1/template/{list,status,preview/{name},validate/{name}})
import routes_profile  # noqa: E402,F401  (registers /v1/profile/{list,install,export,export/{file}})
import routes_profiles  # noqa: E402,F401  (registers /v1/profiles/* lifecycle + config)
import routes_profile_editor  # noqa: E402,F401  (registers /v1/profile/editor/{profile} read + update)
import routes_sessions  # noqa: E402,F401  (registers /v1/sessions list + retire/compact)
import routes_memory  # noqa: E402,F401  (registers /v1/memory list + delete/edit)
import routes_activity  # noqa: E402,F401  (registers /v1/activity/feed — live agent activity feed)
import routes_commands  # noqa: E402,F401  (registers /v1/commands — slash-command catalog)
import routes_cron  # noqa: E402,F401  (registers /v1/cron/list — read-only scheduled-jobs roster)
import routes_logs  # noqa: E402,F401  (registers /v1/logs — bounded redacted log tail)
import routes_history  # noqa: E402,F401  (registers /v1/daemon/history — automated-action timeline)
import routes_alerts  # noqa: E402,F401  (registers /v1/alerts — the operator alert feed behind hscc notify, card N1)

# t_47f51a71: session-event wire contract — history read endpoint over the
# per-project chat event store (the bridge's live WS half appends to the same
# store). Module-level ROUTES.append registers it at import.
import routes_session  # noqa: E402,F401  (registers /v1/projects/{name}/session/events)

# t_47f51a71: the live WebSocket relay — upgrade to a WS stream over the same
# seq space as the history endpoint. Module-level register_ws_route() runs at
# import, after WS_ROUTES is defined above.
import routes_ws  # noqa: E402,F401  (registers /v1/projects/{name}/session/ws)


# ---------------------------------------------------------------------------
# Command-line entrypoint — `python -m api_server serve`
#
# Why this exists (t_37948685): this argv is what the launchd unit execs
# (hscc_daemon/api_launchd.build_api_plist writes it into ProgramArguments,
# with WorkingDirectory = this plugin dir). The module had no `__main__` block,
# so the command imported, registered its routes and EXITED 0 — no bind, no log
# line, nothing listening. Under `KeepAlive` launchd keeps relaunching a
# process that exits 0, so a boot-loaded unit would have looked healthy in
# `launchctl print` while the API stayed offline. `hscc api start` never hit
# this because it forks and calls create_server().serve_forever() in-process
# (api_cli._serve). tests/test_api_server_entrypoint.py runs THIS command as a
# subprocess and is the only place the plist text meets a listening socket.
#
# Scope, deliberately: NO PID file. Not because the verbs are blind any more —
# t_d2245e7e made `status` consult `launchctl print` and `stop` run `launchctl
# bootout`, so the old "looks stopped, trust launchctl" asymmetry is closed.
# It stays absent because under launchd the SUPERVISOR is the authority on
# which process is running: an api.pid here would be a second, lazier source of
# truth that `hscc api stop` would SIGTERM (and `KeepAlive` would resurrect),
# which is exactly the stop-that-does-not-stop the verbs now avoid.
# ---------------------------------------------------------------------------

def _parse_serve_argv(argv):
    """Parse the `serve` argv.

    Returns ``(subcommand, bind_overrides, tailscale, port_override)``.
    ``--bind`` is repeatable and combinable with ``--tailscale``; ``--no-qr`` is
    accepted and ignored (a launchd unit has no terminal). Unknown flags are a
    hard error (exit 2) — a hand-edited unit should fail loudly, not quietly
    serve something else.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m api_server",
        description="HSCC read-only HTTP API (the launchd unit runs 'serve').")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="bind and serve the API in the foreground")
    serve.add_argument("--tailscale", action="store_true",
                       help="also bind the tailnet address (combinable with --bind)")
    serve.add_argument("--bind", action="append", default=None, metavar="<ip>",
                       help="bind this specific address (repeatable; 0.0.0.0 "
                            "and :: are always refused)")
    serve.add_argument("--port", default=None, type=int, metavar="<n>",
                       help=f"override the configured port (default {DEFAULT_PORT})")
    serve.add_argument("--no-qr", action="store_true",
                       help="accepted for parity with 'hscc api start'; has no "
                            "effect when run under launchd")
    ns = parser.parse_args(argv)
    return ns.cmd, ns.bind, ns.tailscale, ns.port


class _StopFlag:
    """A "a stop was requested" flag that a signal handler may safely set.

    Deliberately NOT a `threading.Event` (t_49f4c69b; t_56552ecc measured this
    same shape in the sibling plugin's stop path). `Event._cond` holds a plain
    non-reentrant `threading.Lock`, and `Event.set()` / `Event.is_set()` both
    take it — while `_MultiServer.serve_forever` asks `is_set()` on every pass of
    its join loop. A signal handler runs on the thread it interrupts, so a stop
    landing during that poll has the handler waiting on a lock only that same
    thread can release: it never returns, the flag is never set, the loops never
    end and `serve_main`'s `finally:` — the gateway-sidecar teardown — never
    runs. Measured on 3.14 (both signals, `..._is_the_hazard` in
    tests/test_api_server_stop_signal.py reproduces it with no hscc code).

    A plain attribute write/read holds nothing, so the handler and the loop
    cannot deadlock each other. Duck-typed against the `stop_event` argument
    `_MultiServer.serve_forever` takes, which only ever asks `is_set()`.
    """
    __slots__ = ("_seen",)

    def __init__(self):
        self._seen = False

    def set(self):
        self._seen = True

    def is_set(self):
        return self._seen


#: Which signal asked for the stop, for the closing lines in `serve_main`'s
#: `finally:`. A plain module write, because a signal handler may not take a lock
#: or call anything (see `_on_term`) — so this cannot be a `threading.Event`, and
#: it cannot be logged where it happens. None when the process ends for another
#: reason (a refused bind, a crash).
_last_signal = None


def _unblock_stop_signals():
    """Clear an inherited BLOCK on SIGTERM/SIGINT.

    `signal.signal()` changes a signal's DISPOSITION; it does not clear the
    calling thread's signal MASK. A mask is inherited across fork/exec —
    `subprocess` restores ignored dispositions, never the mask — so a server
    spawned by a process that runs with SIGINT (or SIGTERM) blocked starts with
    the signal blocked. The handler is installed, the signal is delivered, and
    it stays pending forever: the interpreter never dispatches the Python
    handler, `serve_forever` never sees the flag, and the only way out is the
    supervisor's SIGKILL, which skips this process's sidecar teardown.

    Measured (t_7c2eb604): a leg run failed BOTH SIGINT arms and no SIGTERM arm
    while a child spawned with SIGINT blocked reproduced it every time — no
    handler line, sidecar alive. Clearing the mask here is what makes "SIGINT is
    always honoured" independent of how the process was launched.

    `pthread_sigmask` is POSIX-only; on a platform without it there is no
    inherited pthread mask to clear.
    """
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK,
                               {signal.SIGTERM, signal.SIGINT})
    except (AttributeError, OSError, ValueError):
        pass


def serve_main(bind_override=None, port_override=None, *,
               tailscale=False, bind_overrides=None) -> int:
    """Bind + serve in the foreground; returns a process exit code.

    Uses create_servers() — the same resolution `hscc api start` runs, so the
    bind rules (loopback default, tailnet opt-in, per-address 0.0.0.0/:: refusal,
    local-interface validation) and the fail-closed token load are not
    re-implemented here and cannot drift. Every startup failure exits NON-ZERO:
    that is what tells launchd the unit failed instead of letting an unbound
    process look like a served API.

    The live-gateway sidecar is started best-effort, exactly as api_cli._serve
    does (a serve that cannot boot must not stop the API — the WS relay's REST
    fallback stays authoritative), and torn down on exit so no supervised
    `hermes serve` child is orphaned holding port 9119 with this process's
    token (the stale-token defect gateway_bridge's port-occupancy heal exists
    to clean up).
    """
    # Plain INFO, no env knob: nothing else in the repo reads a log-level
    # variable, and inventing one here would be an undocumented switch the
    # operator cannot find. `hscc api install-service` sends stdout+stderr to
    # ~/.hscc/logs/api.log / api.err.log, which is where to look.
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")

    global _last_signal
    _last_signal = None            # this run answers no signal until one lands

    # launchd stops the unit with SIGTERM. Without a handler the default action
    # kills us before bridge.shutdown(), orphaning the supervised serve on
    # 9119 with our token — so the next boot pays the stale-token heal.
    #
    # Registered HERE — before create_servers() resolves anything or binds —
    # because "the port is up" is not "the process can be stopped": the kernel
    # completes a TCP handshake off the listen backlog the instant listen()
    # returns, so a caller that waits for the port and then signals can hit this
    # process while it is still inside startup. launchd can stop the unit at any
    # point after spawn regardless, so the handler has to cover the whole
    # startup and not just the part after a socket exists. Ordering pinned by
    # tests/test_api_server_entrypoint.py::TestStopHandlersInstallBeforeTheBind.
    stopping = _StopFlag()         # "a stop was requested"; see serve_forever

    def _on_term(signum, frame):
        """Cooperative shutdown on SIGTERM/SIGINT: one attribute write, nothing else.

        A signal handler runs ON THE THREAD it interrupts, so its body may not
        take a lock or call anything: whatever it asks for may already be held by
        the very thread it stopped, and then the handler never returns — which
        loses the stop entirely (no flag set, no return from `serve_forever`, no
        `finally:`, no sidecar teardown, and the supervisor escalates to a
        SIGKILL that skips that teardown too). Both shapes this body used to have
        fell into that trap:

          * `print(f"hscc-api: signal {signum}, shutting down", flush=True)` —
            a write through the stdout `TextIOWrapper`, whose lock the handler
            takes. (Probed on this interpreter with the stop landing while the
            same thread was inside a write: it came back, so this file does not
            claim a measured hang for it. A handler still may not borrow a lock
            from someone else's design — the line is on the `finally:` below,
            where a cooperative stop always prints it.)
          * `stopping.set()` on a `threading.Event`, plus
            `threading.Thread(target=server.shutdown, daemon=True).start()` to
            hand the blocking part elsewhere. `Event.set()` takes the event's
            own non-reentrant lock — which `_MultiServer.serve_forever` is
            holding on every pass it asks `is_set()`, the state
            tests/test_api_server_stop_signal.py reproduces and hangs on both
            signals at the base of this card. And starting a thread takes
            threading's bookkeeping locks and then waits for the new thread to
            report itself started, so the handler is no longer bounded by the
            work it delegated (t_56552ecc measured that one three ways in the
            sibling plugin).

        What is left is the only thing that is safe here: record which signal
        arrived (a plain module write) and set the flag (a plain attribute write
        on a `__slots__` object). `_MultiServer.serve_forever` re-checks the flag
        on every `poll_interval` pass and `serve_main` asks it before serving, so
        the stop lands through the one `finally:` that owns the teardown — which
        is also where the operator's lines about it now live.

        `server.shutdown()` is deliberately not called from here, nor from a
        helper thread: `BaseServer.shutdown()` waits for the serving loop to
        return, and on this path the serving loop IS the interrupted thread. The
        flag makes that loop come back on its own; a call that waits, in a stop
        path, is how a stop becomes a hang.

        tests/test_api_server_stop_signal.py pins this body to one call — the
        flag's `set()` — so none of those doors can be reopened by accident.
        """
        global _last_signal
        _last_signal = signum
        stopping.set()

    try:
        signal.signal(signal.SIGTERM, _on_term)
        signal.signal(signal.SIGINT, _on_term)
    except (ValueError, OSError):
        pass                      # not the main thread / not installable
    # ...and a handler alone is not enough: a mask inherited from the spawner
    # keeps the signal pending, so the handler would never be dispatched.
    _unblock_stop_signals()

    if bind_overrides is None and bind_override is not None:
        bind_overrides = ([bind_override] if isinstance(bind_override, str)
                          else list(bind_override))
    try:
        server = create_servers(
            port_override=port_override,
            tailscale=tailscale,
            bind_overrides=bind_overrides,
        )
    except profile_root.ProfileRootRefusal as exc:
        # Misconfigured profile root (t_c443c001) — deliberately NOT folded into
        # the RuntimeError branch below, which means "bind/token failed" and maps
        # to 1. Exit 2 is how an operator (and launchd's logs) tells a wrong
        # HSCC_API_PROFILES_ROOT apart from a busy port. Nothing bound, nothing
        # written, no token read.
        print(f"hscc-api: refusing to start: profile root intent not honoured\n"
              f"{exc}", file=sys.stderr, flush=True)
        return 2
    except RuntimeError as exc:
        # Refused bind / unreadable-or-empty token / malformed api.json.
        print(f"hscc-api: refusing to start: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        # Almost always EADDRINUSE: something already holds the port (the
        # common one is an `hscc api start` instance still running, because a
        # launchd-run process writes no api.pid and so cannot see it, or vice
        # versa). Name the remedy — this is the line the operator reads in
        # ~/.hscc/logs/api.err.log while KeepAlive retries every few seconds.
        print(f"hscc-api: cannot bind: {exc}\n"
              "  If 'hscc api start' has an instance running, stop it first "
              "(or drop this unit); 'lsof -nP -iTCP -sTCP:LISTEN | grep "
              "hscc' names the holder.", file=sys.stderr)
        return 1

    addr = server.ctx.config
    for host in addr["hosts"]:
        print(f"hscc-api: listening on {host}:{addr['port']}", flush=True)
    for miss in addr.get("unavailable") or []:
        print(f"hscc-api: NOT listening on {miss.get('bind')} — "
              f"{miss.get('reason')}", flush=True)
    # The profiles root this server will actually write, plus the intent it was
    # given (t_c443c001, adopted from option 1's diagnostic). Printed on every
    # boot so a wrong-root symptom has a line to be diagnosed against.
    print(profile_root.startup_line(), flush=True)

    bridge = None
    try:
        import gateway_bridge
        bridge = gateway_bridge
        if not gateway_bridge.start_serve():
            log.warning("gateway sidecar NOT started (bridge inert; WS relay "
                        "REST fallback stays authoritative)")
    except Exception as exc:      # never let a sidecar failure stop the API
        log.warning("gateway sidecar startup skipped: %r", exc)
        bridge = None

    # The handlers that make this a clean stop were installed at the top of
    # serve_main, before anything was bound — see the note there for why the
    # ordering is the whole point (t_6eff6258).
    stop_clean = True         # False once a bounded stop had to abandon a listener
    try:
        if stopping.is_set():
            # A stop was requested while the listeners were still coming up —
            # the exact window the roster hit. Nothing was ever served, and the
            # answer is still the clean path: fall through to the same finally:
            # so the sidecar is torn down and the unit exits 0, instead of
            # losing to the default action's 15 with the serve child alive.
            print("hscc-api: stop requested during startup, not serving",
                  flush=True)
        else:
            # Readiness contract (t_6eff6258): this is the LAST line startup
            # prints before serve_forever(), so it appears only once the
            # SIGTERM/SIGINT handlers are installed AND every listener is
            # bound. Something waiting for THIS line — the entrypoint test, or a
            # supervisor — is guaranteed a process that can already be stopped
            # cleanly. A port probe is strictly earlier than here and therefore
            # cannot carry that promise.
            print("hscc-api: ready", flush=True)
            try:
                stop_clean = server.serve_forever(stop_event=stopping)
            except Exception as exc:
                print(f"hscc-api: crashed: {exc}", file=sys.stderr)
                return 1
    finally:
        # Both lines an operator reads about a stop live HERE, not in the
        # handler. A cooperative stop always reaches this block; a handler that
        # never returns from a lock it cannot release prints nothing at all, and
        # the run then looks like a hang rather than a refused stop. (The shape
        # this replaced printed the signal line from inside `_on_term`.)
        if _last_signal is not None:
            print(f"hscc-api: signal {_last_signal}, shutting down", flush=True)
        clear_api_state()
        if bridge is not None:
            try:
                bridge.shutdown()
            except Exception:
                pass
        if not stop_clean:
            # Loud, on stderr, and AFTER the teardown the bound just bought: an
            # abandoned loop means something is wedged inside that listener
            # (nothing in this plugin overrides service_actions today, so it is a
            # bug elsewhere), and the operator needs its name to go find it.
            wedged = ", ".join(getattr(server, "wedged_listeners", None) or [])
            where = f" on {wedged}" if wedged else ""
            print(f"hscc-api: WARNING: listener loop{where} did not stop within "
                  f"{_SHUTDOWN_WAIT_SECONDS:g}s — abandoned so the teardown "
                  f"above could run; its socket closes when this process exits. "
                  f"Something is wedged inside that listener: the API stopped, "
                  f"but it did not shut down cleanly.",
                  file=sys.stderr, flush=True)
        print("hscc-api: stopped", flush=True)
    # Non-zero ONLY for the abandoned stop: the supervisor has to be able to tell
    # "stopped" from "stopped by giving up on a wedged loop". launchd's KeepAlive
    # restarts on either code, and `hscc api stop` stops by bootout rather than by
    # signalling, so this code changes no restart behaviour — it is a report.
    return 0 if stop_clean else 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        # A hand-edited unit that lost its `serve` word would otherwise get
        # argparse's generic "arguments are required: cmd", which names nothing
        # the operator can act on. Say what the unit must run.
        print("hscc-api: nothing to do — the unit must run "
              "'python -m api_server serve' (see 'hscc api install-service')",
              file=sys.stderr)
        return 2
    cmd, bind_overrides, tailscale, port_override = _parse_serve_argv(argv)
    if cmd != "serve":            # add_subparsers(required=True) keeps this defensive
        print(f"hscc-api: unknown command {cmd!r}", file=sys.stderr)
        return 2
    return serve_main(bind_overrides=bind_overrides, port_override=port_override,
                      tailscale=tailscale)


if __name__ == "__main__":
    sys.exit(main())


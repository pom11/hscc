"""Fake huggingface hub as a SEPARATE process (t_f28a2f97 test support).

The memori/fastembed library holds the Python lock across hub connects, so
a fake hub in the pytest process would freeze pytest itself the moment a
connect hangs — a server that must survive a hung client lives in its own
process. Run as::

    python fake_hub.py record    <port> <logfile>   # answer + log every request
    python fake_hub.py blackhole <port>            # accept NOTHING: the
                                                   # connect sits in the
                                                   # backlog and hangs, like
                                                   # a firewalled host

Never imported; spawned by test_offline_hub.py.
"""

import sys


def _record(port: int, logfile: str) -> None:
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def _log(self):
            with open(logfile, "a", encoding="utf-8") as handle:
                handle.write(f"{self.command} {self.path}\n")

        def do_GET(self):
            self._log()
            self.send_response(404)
            self.end_headers()

        def do_HEAD(self):
            self._log()
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):  # silence stderr noise
            pass

    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def _blackhole(port: int) -> None:
    import socket
    import time

    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)          # backlog absorbs the SYNs; nobody ever accepts,
    while True:             # so a connect "succeeds" and the request hangs
        time.sleep(3600)    # forever — the firewalled-hub posture


if __name__ == "__main__":
    mode, port = sys.argv[1], int(sys.argv[2])
    if mode == "record":
        _record(port, sys.argv[3])
    elif mode == "blackhole":
        _blackhole(port)
    else:
        raise SystemExit(f"unknown mode {mode!r}")

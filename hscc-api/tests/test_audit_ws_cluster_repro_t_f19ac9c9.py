"""AUDIT-hscc-api repro tests (card t_f19ac9c9, 2026-12-21) — READ-ONLY audit.

Each test asserts the CORRECT behaviour and is marked ``xfail(strict=True)``:
green today as an xfail, and a strict XPASS the moment the defect is fixed.
No test here execs any binary, opens any network port, or touches ~/.hscc
(only in-process objects and a local AF_UNIX socketpair). See
docs/audit/2026-12/AUDIT-hscc-api.md for the findings these reproduce.
"""

import json
import socket

import pytest

import routes_ops
import routes_profile
import routes_ws
import ws_frame


# --------------------------------------------------------------------------- #
# A — POST /v1/cluster/up: the body's dry_run never reaches the backing
#     (routes_ops.py:771 reads it; routes_ops.py:389 hardcodes dry_run=False)
# --------------------------------------------------------------------------- #

class _FakeEngine:
    def __init__(self):
        self.up_calls = []

    def cmd_cluster_up(self, dry_run):
        self.up_calls.append(dry_run)
        return {"ok": True}


@pytest.mark.xfail(strict=True, reason="AUDIT t_f19ac9c9 A: dry_run=true "
                                       "reaches only the speak branch; the "
                                       "backing is invoked dry_run=False "
                                       "regardless")
def test_cluster_up_dry_run_reaches_the_backing(monkeypatch):
    eng = _FakeEngine()
    monkeypatch.setattr(routes_ops, "_load_cluster_engine", lambda: eng)
    body = json.dumps({"confirm": True, "dry_run": True}).encode()
    routes_ops.handle_cluster_up(None, None, {}, body)
    # Business rule: a dry_run request must preview, never issue — the engine
    # must receive dry_run=True. Today it receives False (the fleet is told
    # to come up) while the response merely drops the `speak` field.
    assert eng.up_calls == [True]


# --------------------------------------------------------------------------- #
# B — WS reassembly state is lost between feeds (ws_frame.iter_frames keeps
#     `curr`/`curr_opcode` local to ONE call; routes_ws._drain_socket calls
#     it fresh per recv → a fragmented message spanning a TCP read dies)
# --------------------------------------------------------------------------- #

def _client_frame(op, payload, fin=True, mask=b"\x01\x02\x03\x04"):
    """One masked client->server frame (single-frame payload < 126 bytes)."""
    b0 = (0x80 if fin else 0x00) | (op & 0x0F)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes([b0, 0x80 | len(payload)]) + mask + masked


@pytest.mark.xfail(strict=True, reason="AUDIT t_f19ac9c9 B: reassembly is "
                                       "per-iter_frames-call state; a "
                                       "CONTINUATION arriving on the next feed "
                                       "raises 'continuation frame without a "
                                       "data frame' instead of finishing the "
                                       "message")
def test_fragmented_message_spanning_feeds_reassembles():
    dec = ws_frame.FrameDecoder()
    first = list(ws_frame.iter_frames(
        dec, _client_frame(ws_frame.OP_TEXT, b"ab", fin=False)))
    assert first == []  # incomplete message: nothing yielded yet (correct)
    rest = list(ws_frame.iter_frames(
        dec, _client_frame(ws_frame.OP_CONTINUATION, b"cd", fin=True)))
    assert rest == [(ws_frame.OP_TEXT, b"abcd")]


# --------------------------------------------------------------------------- #
# D — reassembled total ignores the decoder's max_payload ceiling
#     (each frame passes the per-frame check; the sum is unbounded —
#     ws_frame.iter_frames accumulates `curr` with no total-size fence)
# --------------------------------------------------------------------------- #

@pytest.mark.xfail(strict=True, reason="AUDIT t_f19ac9c9 D: iter_frames "
                                       "bounds each frame at max_payload but "
                                       "reassembles unbounded across "
                                       "CONTINUATIONs")
def test_reassembled_total_respects_max_payload():
    dec = ws_frame.FrameDecoder(max_payload=8)
    # One 3-frame message (fin only on the last CONTINUATION): each frame is
    # 8 bytes and passes the per-frame check; only the 24-byte TOTAL breaks
    # the declared ceiling.
    blob = (
        _client_frame(ws_frame.OP_TEXT, b"x" * 8, fin=False)
        + _client_frame(ws_frame.OP_CONTINUATION, b"x" * 8, fin=False)
        + _client_frame(ws_frame.OP_CONTINUATION, b"x" * 8)
    )
    out = list(ws_frame.iter_frames(dec, blob))
    # Correct: the 24-byte reassembled total exceeds the declared 8-byte
    # ceiling -> refuse. Today the 24-byte message yields with no error.
    assert out == []


# --------------------------------------------------------------------------- #
# C — a client protocol error escapes _drain_socket as WSProtocolError
#     (a 1-byte CLOSE payload -> parse_close_frame raises INSIDE the
#     close-branch try that only catches OSError -> propagates to the
#     dispatcher's generic 500 handler, which attempts a JSON 500 on an
#     ALREADY-UPGRADED socket and logs an 'unhandled error' traceback)
# --------------------------------------------------------------------------- #

@pytest.mark.xfail(strict=True, reason="AUDIT t_f19ac9c9 C: WSProtocolError "
                                       "from a malformed client frame has no "
                                       "handler in the WS session path; a "
                                       "spec-violating client becomes a "
                                       "server-side unhandled 500 instead of a "
                                       "clean drop")
def test_drain_socket_drops_malformed_close_without_raising():
    a, b = socket.socketpair()
    try:
        b.sendall(_client_frame(ws_frame.OP_CLOSE, b"\x03"))  # 1-byte payload
        # 1-byte close payload is a CLIENT protocol error. Correct server:
        # end the session cleanly (return False), never raise.
        assert routes_ws._drain_socket(a, "proj", ws_frame.FrameDecoder()) is False
    finally:
        a.close()
        b.close()


# --------------------------------------------------------------------------- #
# E — POST /v1/profile/install: `source` and `name` reach the hermes CLI
#     argv unvalidated (routes_profile.py:420 -> 297; export by contrast
#     gates on _valid_profile_name at :344)
# --------------------------------------------------------------------------- #

@pytest.mark.xfail(strict=True, reason="AUDIT t_f19ac9c9 E: an option-looking "
                                       "or path-bearing source/name is passed "
                                       "verbatim into ['hermes', 'profile', "
                                       "'install', source, ...] — no "
                                       "validation, unlike the export path")
def test_profile_install_rejects_option_like_source_and_name(monkeypatch):
    seen = {}

    def _fake_run(args, timeout=120):
        class P:
            returncode = 0
            stdout = "Installed profile 'x'"
            stderr = ""
        seen["args"] = list(args)
        return P()

    monkeypatch.setattr(routes_profile, "_run_hermes", _fake_run)
    body = json.dumps({"confirm": True, "source": "--force",
                       "name": "../outside"}).encode()
    routes_profile.handle_profile_install(None, None, {}, body)
    args = seen["args"]
    # Business rule: the two user strings must land as VALUES, never as
    # options/paths the CLI re-interprets (export gates names the same way).
    assert not str(args[2]).startswith("-")   # source consumed as an option
    assert "/" not in args[args.index("--name") + 1]  # name accepted verbatim

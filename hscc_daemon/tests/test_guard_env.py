"""guard_env — the reader that replaced 40+ bare int()/float() at import.

The contract has three clauses, and each is pinned with the shape the REAL
call sites have (module-level guard tunables read from the launchd plist
env):

  1. a good value parses, exactly as the bare int()/float() did;
  2. a bad value = the default — the reader never raises, because the old
     ones raised and that crash-looped the whole daemon;
  3. a bad value logs ONE line naming the setting — silence was the other
     half-bug (the cron-cadence ``except: val = 0`` class).

The ``log_fn`` seam is inject-able precisely so no test writes to a real
~/.hscc: the default binding is lazy and never exercised here (a separate
test pins that a warn WITHOUT the seam still never raises — the real
call sites run exactly that path at import).
"""

import pytest

from hscc_daemon import guard_env


class _Cap(list):
    """Fake sink with the REAL daemon_ops.log(msg, level="INFO") signature —
    a callable that records; the reader calls it exactly that way."""

    def __call__(self, msg, level="INFO"):
        self.append((msg, level))


def _cap():
    return _Cap()


class TestGoodValues:
    @pytest.mark.parametrize("raw,want", [
        ("3", 3), ("0", 0), (" 40 ", 40), ("2.0", 2),
    ])
    def test_int_accepts(self, raw, want):
        assert guard_env.read_int("HSCC_X", 9, env={"HSCC_X": raw}) == want

    @pytest.mark.parametrize("raw,want", [
        ("5", 5.0), ("0.5", 0.5), (" 180 ", 180.0), ("-2", -2.0),
    ])
    def test_float_accepts(self, raw, want):
        assert guard_env.read_float("HSCC_X", 1.0, env={"HSCC_X": raw}) == want

    @pytest.mark.parametrize("reader", [guard_env.read_int, guard_env.read_float])
    @pytest.mark.parametrize("env", [
        {}, {"HSCC_X": None}, {"HSCC_X": ""}, {"HSCC_X": "   "},
    ])
    def test_absent_or_blank_is_the_default_unlogged(self, reader, env):
        log = _cap()
        assert reader("HSCC_X", 7, env=env, log_fn=log) == 7
        assert log == [], "an UNSET value is not a mistake — it must not warn"


class TestBadValuesKeepTheDefault:
    @pytest.mark.parametrize("raw", [
        "60s", "12,000", "twenty", "0x10", "1.2.3",
    ])
    def test_int_rejects_with_one_named_line(self, raw):
        log = _cap()
        assert guard_env.read_int("HSCC_FOO", 3, env={"HSCC_FOO": raw},
                                  log_fn=log) == 3
        assert len(log) == 1
        msg, level = log[0]
        assert level == "WARN"
        assert "HSCC_FOO" in msg and repr(raw) in msg and "default 3" in msg

    def test_python_int_spellings_stay_accepted_as_they_were(self):
        # int() itself accepts "1_200" (PEP 515 underscores) and fullwidth
        # digits. The reader keeps the parse the call sites already had —
        # rejecting what the old code silently ACCEPTED would be a surprise
        # behaviour change, not a fix.
        assert guard_env.read_int("HSCC_X", 3, env={"HSCC_X": "1_200"}) == 1200
        assert guard_env.read_int("HSCC_X", 3, env={"HSCC_X": "２"}) == 2

    @pytest.mark.parametrize("raw", ["10s", "abc", "1.2.3", "infinity", "nan", "-inf"])
    def test_float_rejects_with_one_named_line(self, raw):
        log = _cap()
        assert guard_env.read_float("HSCC_BAR", 2.5, env={"HSCC_BAR": raw},
                                    log_fn=log) == 2.5
        assert len(log) == 1
        msg, level = log[0]
        assert level == "WARN" and "HSCC_BAR" in msg and repr(raw) in msg

    def test_non_finite_is_rejected_not_parsed(self):
        # float("nan") PARSES — that is the trap. A nan threshold makes every
        # comparison False: the guard never fires and never errors.
        log = _cap()
        assert guard_env.read_float("HSCC_T", 5.0, env={"HSCC_T": "nan"},
                                    log_fn=log) == 5.0
        assert guard_env.read_float("HSCC_T", 5.0, env={"HSCC_T": "inf"},
                                    log_fn=log) == 5.0
        assert guard_env.read_int("HSCC_T", 5, env={"HSCC_T": "inf"},
                                  log_fn=log) == 5
        assert len(log) == 3

    def test_fractional_text_is_rejected_for_ints_not_truncated(self):
        log = _cap()
        # int("2.7") raised before; silently becoming 2 would be a NEW lie.
        assert guard_env.read_int("HSCC_T", 5, env={"HSCC_T": "2.7"},
                                  log_fn=log) == 5
        assert len(log) == 1


class TestWarnSeamIsNeverFatal:
    def test_no_seam_no_daemon_still_never_raises(self, monkeypatch, capsys):
        # The real import-time path: no log_fn passed. If the daemon log
        # cannot be reached, the warn degrades to stderr, never an exception
        # (an exception here is the very crash-loop this module deletes).
        monkeypatch.setattr(guard_env, "_LOG", False)
        assert guard_env.read_int("HSCC_T", 5, env={"HSCC_T": "60s"}) == 5
        err = capsys.readouterr().err
        assert "HSCC_T" in err and "60s" in err

    def test_a_broken_log_fn_never_breaks_the_read(self):
        def boom(msg, level):
            raise RuntimeError("log sink on fire")
        assert guard_env.read_int("HSCC_T", 5, env={"HSCC_T": "60s"},
                                  log_fn=boom) == 5

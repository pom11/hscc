"""Every way a pack can die, its `/tmp/hscc-legs-*` dir must not survive it.

`t_34c5a3ed` proved the *test* was wrong to judge a global `/tmp` glob, and in
doing so surfaced the real fact this file guards: a pack whose runner dies in
certain ways leaves its leg-log dir behind. The measurement is in
`docs/audits/leg-tmp-leak_t_b94a2b39.md`; the two rows that matter are:

    signal   runner rc   dir left behind   legs orphaned
    TERM     143         no                0
    INT      130         no                0
    HUP      129         no                2
    PIPE     141         no                2   <- t_5db4cbba closed this
    QUIT     131         YES (3/3)         2
    KILL     137         YES               2

`SIGKILL` is the one death no handler in a shell can beat, so *no* trap can be
the whole answer; the fix that closes it is the bounded sweep at runner start.
The trap family closes the catchable half (QUIT, and per t_5db4cbba also PIPE)
and stops the untrapped fatal signals orphaning N pytests on a host that runs the
fleet control plane.

Three rules this file holds, all learned the expensive way:

  * **Nothing here globs `/tmp/hscc-legs-*` to decide anything.** Every assertion
    names a path this file created or a path the runner PRINTED in its banner.
    A sibling worker's live pack lives in the same namespace, and t_34c5a3ed
    removed the assumption that a run may judge it.
  * **The sweep is never provoked by lowering the floor.** A fabricated dir is
    backdated past the DEFAULT floor with `os.utime` instead. Lowering the floor
    to 1 s would make this suite delete a sibling's two-second-old pack — the
    exact shared-namespace damage the sweep exists to avoid.
  * **An aged fixture is not ours to keep, so it is never the authority.** Age plus
    uid is the sweep's ENTIRE eligibility test, and a dir backdated past the default
    floor is indistinguishable from real SIGKILL litter: any suite that starts on
    this host while a test runs may lawfully take it (`run_tests.sh` sweeps at
    runner start; the queue gate, worker cards and opencode panes pack side by
    side). So every assertion about what a pack's sweep *did* reads that pack's own
    captured stream — the sweep reports itself whenever it runs, `took 0` included.
    A fixture that vanished although its pack provably never swept is an environment
    fact about a host-global namespace, and says so as a skip (`_blame_the_host`),
    never as a red gate blaming code it never touched.
  * **A recorded pid is killed only while the kernel still vouches that it is the
    same process.** The trace pids are exactly the "re-resolved later" shape that
    killed the #876 queue gate (t_6d8f3c14, and the guard's module docstring in
    `scripts/pid_identity.py`): pids recycle on this host, an existence check
    cannot tell "still ours" from "a stranger holds it", and the killpg that
    follows lands on the stranger's group. So the stub stamps its own `lstart`
    into the trace at spawn — a process cannot change it — and every kill
    re-asks identity before signalling. A mismatch is the already-dead case: skip.
"""

import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

import pid_identity

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
RUNNER = SCRIPTS / "run_tests.sh"

#: The ONE literal the runner mktemps under (run_tests.sh:688) — never `$TMPDIR`,
#: by the same argument the sealed-HOME block makes. Tests read it only to build
#: a path they own, never to enumerate other people's.
LEG_ROOT = Path("/tmp")
LEG_PREFIX = "hscc-legs-"

# Real leg names: the runner rejects an unknown leg with exit 64 by design.
LEG_A, LEG_B, LEG_C = "hscc-commands", "sparkrun-hermes", "memori_byodb"
THREE = f"{LEG_A} {LEG_B} {LEG_C}"

#: The knob the sweep reads. Tests use it ONLY to prove the sweep is off when it
#: says off — never to widen it (see the module docstring).
SWEEP_ENV = "HSCC_LEG_SWEEP_MIN_AGE_SECONDS"

#: The merge queue caps one run of this script; a pack can therefore never be
#: alive at an age the default sweep floor exceeds. Pinned below so a future
#: editor cannot quietly make the sweep younger than the longest run it can kill.
QUEUE_CAP_SECONDS = 2400

STUB = """#!/usr/bin/env bash
set -u
tests_arg=""
for a in "$@"; do case "$a" in */tests) tests_arg="$a" ;; esac; done
leg="(none)"
[ -n "$tests_arg" ] && leg="$(basename "$(dirname "$tests_arg")")"
secs=0.2; rc=0
for entry in $STUB_PLAN; do
  name="${entry%%:*}"; rest="${entry#*:}"
  if [ "$name" = "$leg" ]; then secs="${rest%%:*}"; rc="${rest#*:}"; break; fi
done
# The stub stamps its own lstart into the trace at spawn: the ONLY moment
# anything outside the process can be sure it is looking at the process that
# just started. At cleanup the guard re-asks — a recorded pid that answers
# with a different lstart, no lstart, or a zombie, is a pid a stranger now
# holds (or a corpse), and killing it is the #876-gate reaper (t_6d8f3c14).
echo "start $leg $$ $(ps -o lstart= -p $$)" >> "$STUB_TRACE"
sleep "$secs"
echo "end $leg $$" >> "$STUB_TRACE"
if [ "$rc" -ne 0 ]; then
  echo "FAILED $leg/tests/test_stub.py::test_breaks - assert 1 == 2"
else
  echo "7 passed in ${secs}s"
fi
exit "$rc"
"""


def _plan(spec):
    return " ".join(f"{leg}:{secs}:{rc}" for leg, secs, rc in spec)


# The one argv token every recorded leg provably carries: the pack execs the
# stub AS pytest (`$HSCC_TEST_PY -m pytest …`), so a pid answering without
# "pytest" in its command line is not one of this file's legs, no matter
# what its number says. Identity is (lstart, this), re-asked at kill time.
LEG_ARGV_NEEDLE = "pytest"


#: The sweep's own report — printed by `run_tests.sh` whenever the sweep RUNS,
#: including the run that takes nothing. It is the only evidence about a pack's
#: sweep that a stranger on the host cannot forge or erase: dirs in
#: `/tmp/hscc-legs-*` belong to whoever's sweep reaches them first, this pack's
#: captured stream belongs to this test alone.
SWEEP_LINE = re.compile(
    r"^parallel: leg-log sweep: took (\d+) stale leg-log dir\(s\) older than "
    r"(\d+)s \(scanned (\d+)\)", re.M)


def _sweep_report(pack):
    """`(took, scanned, floor)` from this pack's own stream, or None if it never ran."""
    m = SWEEP_LINE.search(pack.text())
    if m is None:
        return None
    return int(m.group(1)), int(m.group(3)), int(m.group(2))


def _blame_the_host(d, why):
    """Stop the test — honestly — when a stranger's sweep took an aged fixture.

    Call this ONLY after the test has proved from its own pack's stream that the
    pack did not sweep. Then a missing fixture has one remaining explanation: a
    concurrent suite started while this test ran, and its start-time sweep applied
    the sweep's only test (age + uid) to a dir this file had deliberately backdated
    past the default floor. That is a fact about a host-global namespace on a box
    where several suites pack at once, not a defect in the code under test, and a
    gate that fails on it blames this branch for a stranger's schedule.
    """
    if not d.exists():
        pytest.skip(
            f"{why}: a concurrent suite's sweep took the aged fixture — "
            f"/tmp/hscc-legs-* is host-global and age+uid is all the sweep asks")


class Pack:
    """The shipped runner, driven through its own `HSCC_TEST_PY` seam.

    Owns exactly two things a test may clean up: the dirs it caused and the
    process session it started. Nothing it does reaches outside those.
    """

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.stub = tmp_path / "stub_py.sh"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.trace = tmp_path / "trace.txt"
        self.trace.write_text("")
        self.log = tmp_path / "run.log"
        self.proc = None
        self.own_dirs = []          # dirs THIS run made (from the banner)
        self.faked = []             # dirs THIS test fabricated

    # ── launching ───────────────────────────────────────────────────────────
    def launch(self, plan, *, parallel=2, legs=THREE, env_extra=None):
        env = dict(os.environ)
        env.update({
            "HSCC_TEST_PY": str(self.stub),
            "STUB_TRACE": str(self.trace),
            "STUB_ARGV": str(self.tmp / "argv.tsv"),
            "STUB_PLAN": plan,
            "HSCC_TEST_LEGS": legs,
            "HSCC_LEG_HEARTBEAT_SECONDS": "0",
        })
        if parallel is None:
            env.pop("HSCC_TEST_PARALLEL", None)
        else:
            env["HSCC_TEST_PARALLEL"] = str(parallel)
        env.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
        if env_extra:
            env.update({k: str(v) for k, v in env_extra.items()})
        fh = open(self.log, "wb")
        self._fh = fh
        self.proc = subprocess.Popen(["bash", str(RUNNER)], stdout=fh,
                                     stderr=subprocess.STDOUT, env=env,
                                     cwd=str(REPO), start_new_session=True)
        return self

    def starts(self):
        """The trace's `start` lines as (leg, pid, lstart-at-spawn) records.

        The pid alone is a lottery ticket (see the module docstring); the
        tuple is what a kill may be attempted on.
        """
        rows = []
        for line in self.trace.read_text().splitlines():
            parts = line.split()
            if parts[:1] == ["start"] and len(parts) >= 3:
                rows.append((parts[1], int(parts[2]),
                             " ".join(parts[3:])))
        return rows

    def wait_for_live_legs(self, n=2, timeout=60):
        """Block until the banner names the dir and n legs reported in."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            m = self.dir()
            if m and len(self.starts()) >= n:
                return m
            time.sleep(0.1)
        raise AssertionError(f"never saw {n} live legs in a pack:\n{self.text()}")

    # ── reading ─────────────────────────────────────────────────────────────
    def text(self):
        try:
            return self.log.read_text()
        except OSError:
            return ""

    def dir(self):
        """The dir THIS run printed in its banner, as a Path or None.

        The runner announces the dir (`leg logs in …`); that announcement is the
        only legitimate way for a test to learn a leg-log path, and t_34c5a3ed
        pins it. It is registered as ours the moment it is seen.
        """
        m = re.search(r"leg logs in (/\S+)", self.text())
        if not m:
            return None
        p = Path(m.group(1))
        if p not in self.own_dirs:
            self.own_dirs.append(p)
        return p

    def orphaned_legs(self):
        """Pids of recorded legs that the kernel still vouches are our legs.

        The pre-fix filter was an existence check (`_alive`): pids recycle on
        this host, existence is not identity, and the killpg that used to
        follow reaped a stranger's group — the #876 queue gate, three times
        in an hour (t_6d8f3c14; output signature: a stream ending
        mid-progress with zero FAILED lines and zero trap lines). A recorded
        pid counts here only while BOTH faces of its identity answer — the
        lstart it stamped at spawn, and the pytest argv the runner exec'd
        into it. Anything else is already-dead and skipped, never retried.
        """
        return [pid for _leg, pid, lstart in self.starts()
                if pid_identity.identity_confirms(
                    pid, lstart, (LEG_ARGV_NEEDLE,))]

    # ── killing ─────────────────────────────────────────────────────────────
    def kill(self, signame, timeout=45):
        self.proc.send_signal(getattr(signal, "SIG" + signame))
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return self.proc.wait(timeout=30)

    def rc_as_a_shell_sees_it(self):
        """The number a dispatcher reads: `128+N` for a signal death.

        `Popen.returncode` reports a signal death as `-N`; every real consumer of
        this script is a shell reading `$?`, which reports `128+N`.
        """
        return self.proc.returncode if self.proc.returncode >= 0 else 128 - self.proc.returncode

    # ── cleanup, strictly inside what this test caused ──────────────────────
    def cleanup(self, kill_runner=None, kill_single_runner=None):
        # The two RETAINED-HANDLE kills (our own unreaped children) need no
        # identity guard — the kernel cannot recycle the pid of a child we
        # have not reaped, and `poll() is None` is exactly that check.
        # Everything recorded-and-re-resolved goes through the guard.
        # `kill_runner`/`kill_single_runner` are the merge_queue-style
        # injection seam: a test pins "mismatch ⇒ the weapon was never
        # reached" without arming it (test_cleanup_never_signals_a_recorded_
        # pid_that_changed_hands).
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for _leg, pid, lstart in self.starts():
            pid_identity.kill_recorded_group(
                pid, signal.SIGKILL, expected_lstart=lstart,
                argv_needles=(LEG_ARGV_NEEDLE,),
                kill_runner=kill_runner,
                kill_single_runner=kill_single_runner)
        holder = getattr(self, "_holder", None)
        if holder is not None and holder.poll() is None:
            try:
                os.killpg(holder.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for d in self.own_dirs + self.faked:
            # A planted symlink must be unlinked, not rmtree'd (rmtree refuses
            # one and would strand every dir later in this list).
            try:
                if d.is_symlink():
                    d.unlink()
                elif d.exists():
                    shutil.rmtree(d)
            except OSError:
                pass
        try:
            self._fh.close()
        except Exception:
            pass

    def fabricate(self, *, age_s, holder=False, files=("legs.tsv", "0-hscc-commands.log")):
        """A plausible leg-log dir, backdated by `age_s`, owned by this test."""
        d = LEG_ROOT / f"{LEG_PREFIX}{os.urandom(3).hex()}"
        d.mkdir(parents=True)
        for name in files:
            (d / name).write_text("")
        stamp = time.time() - age_s
        os.utime(d, (stamp, stamp))
        self.faked.append(d)
        if holder:
            # A live process holding a file open inside it: what a sibling
            # worker's pack looks like to anything that asks about liveness.
            self._holder = subprocess.Popen(
                ["bash", "-c", f"exec 9>> '{d}/0-hscc-commands.log'; sleep 60"],
                start_new_session=True)
        return d


@pytest.fixture
def pack(tmp_path):
    p = Pack(tmp_path)
    yield p
    p.cleanup()


# ── the leak, pinned as a fact about SIGKILL ────────────────────────────────


def test_sigkill_leaves_the_dir_because_no_handler_can_run(pack):
    """The red-before of this card, kept as a shipped-behaviour pin.

    A SIGKILLed shell runs no code at all, so the dir survives: that is the whole
    reason the fix cannot be a trap. Asserting the leak here is deliberate — if a
    future change ever makes this green by removing the sweep, the sweep tests
    below go red and say why.
    """
    pack.launch(_plan([(LEG_A, 30, 0), (LEG_B, 30, 0), (LEG_C, 30, 0)]))
    d = pack.wait_for_live_legs(2)
    rc = pack.kill("KILL")
    assert rc == -9, f"rc={rc}\n{pack.text()}"
    assert d.exists(), "SIGKILL stopped being uncatchable — re-read this card"

    # Non-vacuity for the kill path (t_ffae6728): the two 30 s stubs are
    # live right now, so the identity filter must still call them ours —
    # an over-tight guard would read as green here by silently letting
    # real burners leak. Then the guarded cleanup runs, in-view, and must
    # leave nothing of ours behind (the dir assertion above ran first).
    assert len(pack.orphaned_legs()) == 2, (
        "the identity guard no longer recognises a live leg as ours")
    pack.cleanup()
    assert pack.orphaned_legs() == []


def test_a_sigkill_leaked_dir_is_gone_after_the_next_pack(pack):
    """Candidate 2, end to end: the next pack reclaims the previous one's litter."""
    pack.launch(_plan([(LEG_A, 30, 0), (LEG_B, 30, 0), (LEG_C, 30, 0)]))
    d = pack.wait_for_live_legs(2)
    pack.kill("KILL")
    assert d.exists(), "precondition: the kill leaked"

    # A dir this old cannot belong to a live pack (see the floor pin), so the
    # default sweep is allowed to take it.
    stamp = time.time() - QUEUE_CAP_SECONDS * 4
    os.utime(d, (stamp, stamp))
    second = Pack(pack.tmp)
    try:
        second.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0), (LEG_C, 0.2, 0)]))
        second.wait_for_live_legs(2)
        assert second.proc.wait(timeout=120) == 0
        assert not d.exists(), "a stale leg-log dir survived the sweep"
        report = _sweep_report(second)
        assert report is not None, f"the sweep ran silently:\n{second.text()}"
        assert report[0] >= 1, f"the sweep reported taking nothing: {report}"
    finally:
        second.cleanup()


def test_the_sweep_is_off_when_its_floor_says_off(pack):
    """`0` must disable it — the escape hatch a shared host may need."""
    d = pack.fabricate(age_s=QUEUE_CAP_SECONDS * 4)
    pack.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0), (LEG_C, 0.2, 0)]),
                env_extra={SWEEP_ENV: 0})
    assert pack.proc.wait(timeout=120) == 0
    # The pack's own stream is the authority: the sweep reports itself whenever the
    # block runs (took 0 included), so the absence of a report means `0` skipped the
    # block — which IS the property. And no other suite on this host can add or hide
    # a line in a stream this test captured itself.
    assert "leg-log sweep" not in pack.text(), \
        f"the sweep ran with the floor at 0:\n{pack.text()}"
    # The consequence — the aged dir really survived — is still checked, but only
    # while the namespace happens to be ours to observe: a sibling suite's
    # start-time sweep is entitled to take a dir aged past the default floor, and
    # nothing can tell its work apart afterwards. t_09a601df.
    _blame_the_host(d, "the floor said off")


def test_a_sweep_that_ran_reports_itself_even_taking_nothing(pack):
    """`took 0` must be a report, not a silence.

    The line used to print only for `took > 0`, which made "this host has no litter"
    and "the reclaim deletes nothing here" byte-identical. That is how #825 shipped a
    sweep that was a no-op on the Linux runner (`stat -f %m` answers prose and exits 0,
    so every candidate was skipped) with every must-survive case in this file green —
    t_3d406a71 paid a card for that blind spot. Everything asserted here is on this
    pack's own stream, so it holds however busy the host is: the NUMBERS depend on
    other suites' litter, the LINE does not.
    """
    pack.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0), (LEG_C, 0.2, 0)]))
    assert pack.proc.wait(timeout=120) == 0
    report = _sweep_report(pack)
    assert report is not None, f"a sweep that ran said nothing:\n{pack.text()}"
    took, scanned, floor = report
    assert took <= scanned, f"the sweep took {took} dirs but saw {scanned}"
    assert floor >= QUEUE_CAP_SECONDS, f"the report contradicts the floor pin: {floor}s"


# ── the safety property the sweep must never lose ───────────────────────────


def test_a_pack_still_running_is_never_swept(pack):
    """The reason t_34c5a3ed refuses to sweep: a sibling's pack is in this namespace.

    A dir with a live holder and a *fresh* mtime is what a sibling worker's pack
    looks like — including one whose pytest is mid-run and has touched nothing in
    its own dir for minutes. Age is what distinguishes it from litter, so age is
    what the sweep reads, and this is the assertion that keeps it that way.
    """
    d = pack.fabricate(age_s=0, holder=True)
    pack.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0), (LEG_C, 0.2, 0)]))
    assert pack.proc.wait(timeout=120) == 0
    assert d.exists(), "the sweep deleted a leg-log dir that is still in use"
    assert (d / "0-hscc-commands.log").exists(), "the sweep emptied a live dir"


def test_the_sweep_never_follows_a_symlink(pack):
    """`/tmp` is world-writable and sticky: a planted name must not become a lever."""
    target = pack.tmp / "someone-elses-tree"
    target.mkdir()
    (target / "keep.txt").write_text("x")
    link = LEG_ROOT / f"{LEG_PREFIX}{os.urandom(3).hex()}"
    link.symlink_to(target, target_is_directory=True)
    pack.faked.append(link)
    stamp = time.time() - QUEUE_CAP_SECONDS * 4
    os.utime(link, (stamp, stamp), follow_symlinks=False)

    pack.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0), (LEG_C, 0.2, 0)]))
    assert pack.proc.wait(timeout=120) == 0
    assert target.exists() and (target / "keep.txt").exists(), \
        "the sweep followed a symlink out of the leg-log namespace"


def test_the_sweep_floor_is_older_than_any_run_the_queue_can_produce():
    """The whole safety argument, as an assertion.

    `mtime` alone decides, and it is only sound while the floor is older than the
    longest pack that can exist. That bound is not a guess: the merge queue caps
    one invocation of this script, so a dir older than the cap is by definition
    not being written. If the floor drops under the cap, delete this test only by
    adding a real liveness check.
    """
    src = RUNNER.read_text()
    m = re.search(rf"{SWEEP_ENV}:-([\d]+)", src)
    assert m, f"{SWEEP_ENV} default not found in {RUNNER}"
    floor = int(m.group(1))
    assert floor >= QUEUE_CAP_SECONDS, (
        f"sweep floor {floor}s is not older than one capped queue run "
        f"({QUEUE_CAP_SECONDS}s): a live pack could be swept")
    assert floor >= QUEUE_CAP_SECONDS * 2, (
        "the floor needs real margin over the queue cap, not one timeout's worth")


def test_the_sweep_is_not_on_the_serial_path(pack):
    """The sweep stays pack-only; a serial run gains no sweep line.

    Recorded as a deliberate scope line, not an oversight: litter is created by
    packed runs, so a serial host never reclaims it. Widening the sweep to the
    serial path would put a new line in the stream the queue parses, which is a
    different decision with its own evidence.

    Asked for as `HSCC_TEST_PARALLEL=1`, not UNSET (t_97013930 made UNSET the
    packed default — an unset run here would no longer be the serial path the
    claim is about). The old marker was "no `parallel:` line at all"; the serial
    posture now self-reports exactly one line, so the pin narrows to what it has
    always actually been about — the sweep line — and pins the serial stream's
    width at one too.
    """
    d = pack.fabricate(age_s=QUEUE_CAP_SECONDS * 4)
    pack.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0)]), parallel=1)
    assert pack.proc.wait(timeout=120) == 0
    text = pack.text()
    parallel_lines = [l for l in text.splitlines() if "parallel:" in l]
    assert len(parallel_lines) == 1 and "running SERIALLY" in parallel_lines[0], (
        f"the serial stream grew beyond its one self-reporting line: "
        f"{parallel_lines}")
    assert "leg-log sweep" not in text, "the sweep ran on the serial path"
    # One line, and it is not a sweep: the aged dir's fate stays the host's.
    _blame_the_host(d, "the serial path never sweeps")


# ── the catchable half: signals the runner does not trap today ──────────────


@pytest.mark.parametrize("signame,expect_rc", [("QUIT", 131), ("HUP", 129), ("PIPE", 141)])
def test_a_fatal_signal_the_runner_does_not_trap_still_cleans_up(pack, signame, expect_rc):
    """QUIT leaked its dir in 3/3 measured trials; QUIT/HUP/PIPE orphaned both legs.

    Each handler must keep the `128+N` code a shell would have reported — every
    consumer of this script reads `$?`, and rc=143 being explainable is a
    standing contract (t_6bb29d46).

    `SIGPIPE` was NOT in this table until t_5db4cbba. `t_b94a2b39` had left it out
    because trapping it in a script that pipes through `head`/`tr` changes error
    paths it had not measured; t_5db4cbba measured them (every pipe site in the
    runner, the closed-reader posture, and the handler's own banner into the
    closed pipe) and found the feared benign case does not exist — `| head`
    already kills the pack today with rc 141. See
    `docs/audits/sigpipe-orphan-legs_t_5db4cbba.md`. The two numbers that decided
    it, both against the pre-fix runner: `kill -PIPE` orphaned 2.0 legs and an
    early-closing reader orphaned 1.0, with the pack still mid-flight.
    """
    pack.launch(_plan([(LEG_A, 30, 0), (LEG_B, 30, 0), (LEG_C, 30, 0)]))
    d = pack.wait_for_live_legs(2)
    pack.kill(signame)
    assert pack.rc_as_a_shell_sees_it() == expect_rc, \
        f"SIG{signame} changed the code a dispatcher reads: {pack.rc_as_a_shell_sees_it()}"
    assert not d.exists(), f"SIG{signame} left the leg-log dir behind"
    assert pack.orphaned_legs() == [], (
        f"SIG{signame} orphaned the legs that were in flight")


def test_the_term_path_still_reports_what_it_reported_before(pack):
    """Regression guard for the handler refactor: rc 143, named legs, no residue."""
    pack.launch(_plan([(LEG_A, 30, 0), (LEG_B, 30, 0), (LEG_C, 30, 0)]))
    d = pack.wait_for_live_legs(2)
    assert pack.kill("TERM") == 143
    out = pack.text()
    assert "RECEIVED SIGTERM" in out, out
    m = re.search(r"during suite: (.*)$", out, re.M)
    assert m and set(m.group(1).split()) == {LEG_A, LEG_B}, out
    assert not d.exists()
    assert pack.orphaned_legs() == []


def test_the_sweep_line_cannot_join_the_handback_digest(pack):
    """A new line in the pack's stream must not read as a leg failure.

    `merge_queue` builds a red gate's handback from anchored patterns; the sweep
    line is prefixed exactly like the `parallel: done` line for this reason.
    """
    from hscc_daemon import merge_queue as mq
    d = pack.fabricate(age_s=QUEUE_CAP_SECONDS * 4)
    pack.launch(_plan([(LEG_A, 0.2, 0), (LEG_B, 0.2, 0), (LEG_C, 0.2, 0)]))
    assert pack.proc.wait(timeout=120) == 0
    assert d.exists() is False
    lines = pack.text().splitlines()
    assert any(l.startswith("parallel: leg-log sweep:") for l in lines), pack.text()
    assert not [l for l in mq._failure_lines(pack.text()) if "leg-log sweep" in l], pack.text()


# ── the sweep must be proven to DELETE, not merely to refrain ───────────────
# Both red gates of PR #825 were this file's two positive sweep tests, and the
# reason they were the ONLY two that failed is the reason these exist: a sweep
# that deletes nothing passes every test that expects a dir to survive.
# `test_a_pack_still_running_is_never_swept` and `test_the_sweep_is_off_when_its_
# floor_says_off` stayed green the whole time the reclaim did nothing at all.
# These attack that asymmetry at the two places it actually broke, on the host
# running them, without needing a mounted `/tmp` to reproduce.

OWNER_HELPER = SCRIPTS / "leg_tmp_sweep_owner.sh"


def _owner_probe(tmp_path):
    """Source the helper and call it the way run_tests.sh does.

    Deliberately NOT `_leg_tmp_sweep_owner` inside `$(…)`: the helper answers
    through shell variables and a command substitution is a subshell, so the
    probed stat format would die with the subshell and the caller would run a
    bare `stat` for every candidate. That mistake is one of the two this pins.
    """
    script = tmp_path / "call_helper.sh"
    script.write_text(
        "set -u\n"
        f'. "{OWNER_HELPER}"\n'
        "_leg_tmp_sweep_owner >/dev/null 2>&1 || true\n"
        "printf 'owner=%s\\nfmt=[%s]\\n' "
        '"$_leg_tmp_probe_owner_out" "$_leg_tmp_uid_fmt"\n'
    )
    out = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                         env={**os.environ, "HOME": str(tmp_path)})
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_the_owner_helper_is_asked_who_owns_our_own_tmp_dir(tmp_path):
    """The sweep's one question — whose dirs may we take — answered on THIS host.

    Answered by making a dir in the leg-log namespace and asking the filesystem
    who owns it, never by comparing a candidate against `id -u`: on a runner
    whose `/tmp` is a mount whose owner is not the mounter those two answers
    differ for the SAME directory, and the second files our own litter under
    "another account" forever. Measured on the `leg scripts` leg of PR #825.
    """
    probe = _owner_probe(tmp_path)
    owner = probe.splitlines()[0].split("=", 1)[1]
    assert owner == str(os.getuid()), (
        f"the probe answered {owner!r} for a dir this process creates itself; "
        f"the sweep would skip every candidate: {probe}")
    assert "fmt=[-c %u]" in probe or "fmt=[-f %u]" in probe, (
        f"no stat format answered with a uid, so the sweep has nothing to ask "
        f"the candidates with: {probe}")


@pytest.mark.parametrize("fmt", ["-c %Y", "-f %m", "-c %u", "-f %u"])
def test_no_stat_format_this_sweep_considers_answers_with_prose(fmt):
    """The mechanism of both failures, asserted on whatever host runs this.

    `stat` has two flag pairs this sweep could ask with, and on the host where
    each is NOT the native one it does not fail — it exits 0 and answers prose.
    GNU `stat -f %m` prints a filesystem-info block; BSD `stat -c %Y` prints the
    whole traditional listing. A `stat -f %m … || stat -c %Y …` chain therefore
    never reaches its fallback, hands the prose to a numeric guard, and skips
    every candidate in silence. So: a format is either unusable (non-zero) or it
    answers with a number. Never both.
    """
    out = subprocess.run(["stat"] + fmt.split() + [str(REPO)],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return  # this host's stat does not speak this format: honest, and safe
    assert out.stdout.strip().isdigit(), (
        f"`stat {fmt}` exits 0 but answers {out.stdout[:70]!r} — prose, not a "
        f"number. Any sweep that trusts this format without probing it reads "
        f"every dir as unreadable and deletes nothing, quietly.")


def test_the_sweep_never_compares_a_candidate_against_id_u():
    """The rule the first version of this sweep broke, written down.

    It read `stat -f %u … || stat -c %u …` and compared the answer to `id -u`.
    Both halves were wrong on a Linux runner, and wrong in the direction that
    reads as a pass. Ask the helper instead.
    """
    src = RUNNER.read_text()
    start = src.index("reclaim the dirs a killed pack")
    end = src.index('leg logs in $LEG_TMP', start)
    sweep = src[start:end]
    assert "id -u" not in sweep, (
        "the sweep is comparing an owner against `id -u` again — on a mounted "
        "/tmp that is not the number `stat` reports for a dir we own")
    assert "_leg_tmp_sweep_owner" in sweep, "the sweep stopped asking the helper"
    assert "$(_leg_tmp_sweep_owner" not in sweep, (
        "the helper was called inside a command substitution: it answers through "
        "shell variables, which die with the subshell, and the caller then runs a "
        "bare `stat` whose prose output skips every candidate silently")


# ── the guard, pinned without a live fire (t_ffae6728) ─────────────────────


def _record_into(sink):
    def kill(pgid, sig):
        sink.append((pgid, sig))
    return kill


def _sleeper_with_argv(token):
    """A live, unreaped child whose argv carries `token` (burner-shaped $0)."""
    return subprocess.Popen(["/bin/sh", "-c", "sleep 30; :", token],
                            start_new_session=True)


def test_cleanup_never_signals_a_recorded_pid_that_changed_hands(tmp_path):
    """The #876 gate reaper, pinned as a gate property (t_6d8f3c14).

    A trace line claiming "pid X is my leg" is worth exactly the identity
    behind it. Here both recorded pids are REAL and live — the only defect
    is the one the race leaves behind, a recorded identity that no longer
    matches — and the injected kill-runners pin that a mismatch is never
    handed a weapon. The second line is the non-vacuity control: a
    recorded pid whose identity still answers (lstart + the pytest argv
    face) must reach the runner. Both are fakes, so nothing is signalled
    and both children are ours to reap.
    """
    def_true = "Tue Jan 1 00:00:00 2001"   # a mismatch, not a format error
    stranger = _sleeper_with_argv("hscc-stranger-not-a-leg")
    control = _sleeper_with_argv("pytest-under-guard")
    try:
        s_ident = pid_identity.identity_of(stranger.pid)
        c_ident = pid_identity.identity_of(control.pid)
        assert s_ident and c_ident, "children died before they could be recorded"

        pack = Pack(tmp_path)
        pack.trace.write_text(
            "start hscc-commands %d %s\n" % (stranger.pid, def_true)
            + "start sparkrun-hermes %d %s\n" % (control.pid, c_ident[0]))

        killpg_calls, kill_calls = [], []
        pack.cleanup(kill_runner=_record_into(killpg_calls),
                     kill_single_runner=_record_into(kill_calls))

        assert killpg_calls == [(control.pid, signal.SIGKILL)], (
            "a mismatched recorded pid was handed the group kill, or the "
            "matched control was skipped — either reopens t_6d8f3c14")
        assert kill_calls == [], (
            "the fallback kill ran even though killpg answered")
        assert stranger.poll() is None and control.poll() is None
    finally:
        for proc in (stranger, control):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)


# ── why trapping SIGPIPE is safe, as a pin rather than as a paragraph ────────
#
# t_b94a2b39 left SIGPIPE out because `run_tests.sh` pipes through `head`/`tr` and
# nobody had measured what a PIPE trap does at those sites. t_5db4cbba measured
# them (docs/audits/sigpipe-orphan-legs_t_5db4cbba.md) and the safety of the trap
# rests on ONE structural fact: a self-inflicted SIGPIPE needs the SHELL to be the
# writer, and no pipe in this script has one. Freeze the fact, so that the day
# someone adds `… | head` to a 1000-line script the answer is a re-measurement and
# not a surprise at 3 a.m. in a gate.

#: Builtin writers that perform their own write in the shell process, so a closed
#: reader raises SIGPIPE *in the shell* rather than in a child.
_SHELL_WRITERS = r"\b(echo|printf|read)\b"

#: Consumers that are entitled to stop reading before the writer is done.
_EARLY_CLOSERS = r"(head|wc|grep|sed|awk)\b"


def _code_lines(script):
    """`run_tests.sh` minus comment-only lines — a `#` cannot write to a pipe."""
    return [l for l in script.splitlines() if not l.lstrip().startswith("#")]


def test_no_pipe_in_the_runner_has_a_builtin_writer_and_an_early_closer():
    """The measured safety property behind `trap … PIPE` (t_5db4cbba).

    Every pipe in the runner is a command substitution with an EXTERNAL writer
    (`$(ps … | tr …)` ×4, and one `$(ls … | wc -l | tr -d ' ')` at port time):
    the writer is an external command, so a closed reader kills the child and
    not the shell. Measured (t_5db4cbba, 3 sites on its base; the same class
    re-measured at 5 on the port): those sites are rc 0 with the trap installed
    and rc 0 without it.

    The combination this pins — a builtin writing into a consumer that may close
    early — is the one that would make the trap fatal at a site nobody
    enumerated. It is asserted to be empty, and the pin has teeth: inserting
    `echo x | head -1` into the script turns this test red by name.
    """
    src = RUNNER.read_text()
    hits = [
        (n, l.strip()) for n, l in enumerate(_code_lines(src), 1)
        if re.search(_SHELL_WRITERS + r"[^|]*\|\s*" + _EARLY_CLOSERS, l)
    ]
    assert hits == [], (
        "a pipe with a SHELL writer and an early-closing consumer appeared in "
        f"run_tests.sh: {hits}\n"
        "That is exactly the site t_5db4cbba measured away before trapping "
        "SIGPIPE. Re-run docs/audits/support/t_5db4cbba/sigpipe_probe.py and the "
        "arms in the audit before changing the trap family, rather than editing "
        "this assertion.")


def test_the_fatal_trap_family_is_term_int_hup_quit_pipe_with_128n_codes():
    """The family, its codes, and the reason each member is there.

    The codes are not decoration: a dispatcher and the merge queue parse them, so
    `128+N` per signal is pinned here rather than trusted to a re-raise nobody
    re-checks. `PIPE` is the member t_b94a2b39 declined and t_5db4cbba added — if
    it disappears again the orphans come back with it, which is what
    `test_a_fatal_signal_the_runner_does_not_trap_still_cleans_up[PIPE]` catches
    behaviourally; this catches it structurally, naming the signal.
    """
    src = RUNNER.read_text()
    routed = re.findall(r"trap '_on_fatal_signal (\w+) (\d+)' (\w+)", src)
    assert {sig: int(code) for sig, code, _trap in routed} == {
        "HUP": 129, "QUIT": 131, "PIPE": 141}, (
        f"the fatal-signal family drifted: {routed}\n"
        "Each fallback must be 128+N for its own signal — the dispatcher and the "
        "queue read those numbers (rc=143 explainability, t_6bb29d46).")
    # Each handler must be installed for the signal it names, not just mention it.
    assert sorted(sig for _, _, sig in routed) == ["HUP", "PIPE", "QUIT"], (
        f"a routed handler is installed for the wrong signal: {routed}")
    # TERM and INT are handled by their own named handlers, not this family.
    assert "trap on_sigterm TERM" in src, "the TERM handler was the original reason"
    assert "trap on_sigint INT" in src, "INT belongs to the pack's own Ctrl-C path"

import subprocess
from pathlib import Path

import apply_patches


def _git(d, *args):
    return subprocess.run(["git", "-C", str(d), *args],
                          capture_output=True, text=True)


def _init_repo(d: Path):
    d.mkdir(parents=True, exist_ok=True)
    _git(d, "init", "-q")
    _git(d, "config", "user.email", "t@t")
    _git(d, "config", "user.name", "t")
    (d / "f.txt").write_text("line1\n")
    _git(d, "add", "f.txt")
    _git(d, "commit", "-qm", "base")


def _make_patch(tmp_path) -> Path:
    """Create a one-commit patch from a scratch repo."""
    src = tmp_path / "src"
    _init_repo(src)
    (src / "f.txt").write_text("line1\nline2\n")
    _git(src, "commit", "-aqm", "add line2")
    out = tmp_path / "patches"
    out.mkdir()
    _git(src, "format-patch", "-1", "-o", str(out))
    return next(out.glob("*.patch"))


def test_list_patches_reads_real_set():
    # The repo ships real hermes patch set; sparkrun is empty (patches
    # landed upstream as 9e4513f + 37a7bdb).
    assert len(apply_patches.list_patches("hermes")) >= 1
    assert len(apply_patches.list_patches("sparkrun")) == 0


def test_check_passes_when_patch_applies(tmp_path, monkeypatch):
    patch = _make_patch(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "synthetic", patch.parent)
    target = tmp_path / "target"
    _init_repo(target)  # same base → patch applies cleanly
    res = apply_patches.apply_set("synthetic", target, check=True)
    assert res["ok"] is True
    assert res["patches"][0]["applies"] is True


def test_check_fails_when_upstream_moved(tmp_path, monkeypatch):
    patch = _make_patch(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "synthetic", patch.parent)
    target = tmp_path / "target"
    _init_repo(target)
    # Upstream advanced incompatibly: the context the patch expects is gone.
    (target / "f.txt").write_text("totally different content\n")
    _git(target, "commit", "-aqm", "upstream moved")
    res = apply_patches.apply_set("synthetic", target, check=True)
    assert res["ok"] is False
    assert res["patches"][0]["applies"] is False
    assert res["patches"][0]["error"]


def test_apply_for_real_commits_patch(tmp_path, monkeypatch):
    patch = _make_patch(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "synthetic", patch.parent)
    target = tmp_path / "target"
    _init_repo(target)
    res = apply_patches.apply_set("synthetic", target, check=False)
    assert res["ok"] is True
    assert (target / "f.txt").read_text() == "line1\nline2\n"


def test_apply_aborts_cleanly_on_conflict(tmp_path, monkeypatch):
    patch = _make_patch(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "synthetic", patch.parent)
    target = tmp_path / "target"
    _init_repo(target)
    (target / "f.txt").write_text("conflict\n")
    _git(target, "commit", "-aqm", "moved")
    res = apply_patches.apply_set("synthetic", target, check=False)
    assert res["ok"] is False
    assert res["failed_on"]
    # am must have been aborted — repo is not mid-am
    status = _git(target, "status").stdout
    assert "rebase" not in status.lower() and "am" not in status.lower().split("\n")[0]


def test_non_git_target_errors(tmp_path, monkeypatch):
    patch = _make_patch(tmp_path)
    monkeypatch.setitem(apply_patches.SETS, "synthetic", patch.parent)
    plain = tmp_path / "plain"
    plain.mkdir()
    res = apply_patches.apply_set("synthetic", plain, check=True)
    assert res["ok"] is False
    assert "not a git checkout" in res["error"]


def test_missing_patch_dir_is_fault_not_quiet_success(tmp_path, monkeypatch):
    """A MISSING patch set dir must be an environment fault (ok:false), NOT the
    same as a legitimately-empty set (ok:true). bootstrap.sh:236-241 greps for
    '\"ok\": true' to decide whether to apply — a silent ok:true would make it
    print 'hermes patches applied' while a fresh checkout never gets patched.
    Regression for the empty-set guard added in 3f4c388, which conflated
    'empty because patches landed upstream' with 'patch dir is gone'."""
    monkeypatch.setitem(apply_patches.SETS, "missing", tmp_path / "nope")
    res = apply_patches.apply_set("missing", tmp_path, check=True)
    assert res["ok"] is False
    assert "not found" in res["error"]
    # NOT the quiet-success shape bootstrap.sh greps for ('"ok": true') → it
    # must be a hard fault, so a fresh checkout is never silently left unpatched.
    assert "error" in res


# ── RT-6 (t_d5c598c1): the carrier set must be RE-appliable ──────────────────
# A once-patched runtime used to fail --check on the first already-applied
# patch (ok:false), bootstrap.sh read that as "upstream drifted", skipped the
# apply stage, and no NEW carrier patch could ever land again — that is how
# 0014 stayed missing from the live runtime while sitting in this set since
# #1028. These tests pin the skip-already-applied rule and the 0014 pin the
# card demands.


def _make_series(tmp_path, subjects):
    """Roll N sequential commits (independent files) as N format-patch files."""
    src = tmp_path / "src"
    _init_repo(src)
    out = tmp_path / "carrier"
    out.mkdir()
    for i, subj in enumerate(subjects):
        (src / f"g{i}.txt").write_text(f"content {i}\n")
        _git(src, "add", "-A")
        _git(src, "commit", "-qm", subj)
    _git(src, "format-patch", f"-{len(subjects)}", "-o", str(out))
    return sorted(out.glob("*.patch"))


def test_carrier_apply_set_includes_0014():
    """RT-6 pin: 0014 (worker startup fatal books named reason) is IN the
    hermes apply set. The set is a glob over patches/hermes, so this fails
    the moment the artifact is dropped or renamed off the 0014 prefix."""
    patches = apply_patches.list_patches("hermes")
    n0014 = [p for p in patches if p.name.startswith("0014-")]
    assert n0014, f"0014 missing from {set(apply_patches.list_patches('hermes'))!r}"
    subject = apply_patches.patch_subject(n0014[0])
    assert subject and "named reason" in subject, subject


def test_carrier_files_and_manifest_rows_agree():
    """Every carrier patch file has a MANIFEST row and vice-versa — 0014's
    row (#1028) and its file may never drift apart again."""
    import re
    manifest = (apply_patches.REPO_ROOT / "patches" / "MANIFEST.md").read_text()
    rows = set(re.findall(r"^\|\s*(0\d{3})\s*\|", manifest, re.M))
    files = {p.name[:4] for p in apply_patches.list_patches("hermes")}
    assert rows == files


# ── From: headers must carry a PUBLIC address (reviewer, 12-28) ──────────────
# This repo is public and every From: header here becomes the author identity
# of a commit in every checkout the carrier set is applied to. A personal
# address in one of these lines is therefore published twice: once in the
# blob, once in every patched runtime's history. Allowed: a GitHub noreply
# address, @localhost, or @example.com (the three identities already in use).


def _carrier_from_email(patch):
    """The address inside the format-patch ``From:`` header, lowercased;
    '' if the header exists without a <...>, None if there is no header."""
    for line in patch.read_text(errors="replace").splitlines():
        if line.startswith("From: "):
            head, sep, rest = line.partition("<")
            return rest.partition(">")[0].strip().lower() if sep else ""
    return None


def _from_address_is_public(email):
    domain = email.rsplit("@", 1)[-1]
    return ("noreply" in email or domain in ("localhost", "example.com")
            or domain.endswith(".example.com"))


def test_carrier_from_headers_carry_public_addresses():
    offenders = []
    for p in apply_patches.list_patches("hermes"):
        email = _carrier_from_email(p)
        if email is None or not _from_address_is_public(email):
            offenders.append(p.name)
    assert not offenders, (
        "private From: address in the public carrier set: " + ", ".join(offenders))


def test_check_green_when_set_already_applied(tmp_path, monkeypatch):
    """Regression (RT-6): a fully-patched checkout must --check ok:true with
    each patch marked already. Pre-fix, git apply --check of the applied 0001
    failed and bootstrap.sh's '\"ok\": true' gate skipped the whole stage."""
    series = _make_series(tmp_path, ["rt6 carrier one", "rt6 carrier two"])
    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)
    target = tmp_path / "target"
    _init_repo(target)
    assert apply_patches.apply_set("carrier", target, check=False)["ok"] is True

    res = apply_patches.apply_set("carrier", target, check=True)
    assert res["ok"] is True, res
    assert all(x.get("already") is True for x in res["patches"]), res["patches"]


def test_apply_skips_applied_and_lands_the_new_patch(tmp_path, monkeypatch):
    """The RT-6 story in miniature: runtime already carries carrier one; a
    re-bootstrap with the grown set (one + two) must SKIP one and LAND two."""
    series = _make_series(tmp_path, ["rt6 carrier one", "rt6 carrier two"])
    first = tmp_path / "first"
    first.mkdir()
    (first / series[0].name).write_text(series[0].read_text())
    monkeypatch.setitem(apply_patches.SETS, "carrier", first)
    target = tmp_path / "target"
    _init_repo(target)
    apply_patches.apply_set("carrier", target, check=False)  # one only

    # Grow the set in place (a #1028-style carry), then re-run it.
    grown = tmp_path / "grown"
    grown.mkdir()
    for p in series:
        (grown / p.name).write_text(p.read_text())
    monkeypatch.setitem(apply_patches.SETS, "carrier", grown)
    res = apply_patches.apply_set("carrier", target, check=False)
    assert res["ok"] is True, res
    assert res["applied_count"] == 1, res  # only the missing patch was committed
    assert res["patches"][0].get("skipped") == "already in history"
    assert res["patches"][1]["applied"] is True and "skipped" not in res["patches"][1]
    assert (target / "g0.txt").exists() and (target / "g1.txt").exists()


def test_apply_is_idempotent_second_pass_is_a_noop(tmp_path, monkeypatch):
    """Two consecutive full applies leave the tree and history identical."""
    series = _make_series(tmp_path, ["rt6 idem a", "rt6 idem b"])
    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)
    target = tmp_path / "target"
    _init_repo(target)
    assert apply_patches.apply_set("carrier", target, check=False)["ok"] is True
    before = _git(target, "rev-parse", "HEAD").stdout

    res = apply_patches.apply_set("carrier", target, check=False)
    assert res["ok"] is True and res["applied_count"] == 0, res
    assert _git(target, "rev-parse", "HEAD").stdout == before


def test_drift_still_fails_loud_beside_applied_sibling(tmp_path, monkeypatch):
    """The skip rule must never mask real drift: an applied sibling plus an
    unapplicable patch is still ok:false, failed_on the drifting one."""
    series = _make_series(tmp_path, ["rt6 drift a", "rt6 drift b"])
    first = tmp_path / "first"
    first.mkdir()
    (first / series[0].name).write_text(series[0].read_text())
    monkeypatch.setitem(apply_patches.SETS, "carrier", first)
    target = tmp_path / "target"
    _init_repo(target)
    apply_patches.apply_set("carrier", target, check=False)  # a lands
    # Upstream moves g1 out from under patch b.
    (target / "g1.txt").write_text("conflicting upstream content\n")
    _git(target, "commit", "-aqm", "upstream moved g1")

    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)
    res = apply_patches.apply_set("carrier", target, check=False)
    assert res["ok"] is False and res["failed_on"] == series[1].name, res
    # a was skipped, not re-am'd: exactly the two legit commits + the move
    subs = _git(target, "log", "--format=%s").stdout
    assert subs.count("rt6 drift a") == 1


def test_apply_history_unreadable_fails_loud(tmp_path, monkeypatch):
    """'cannot read history' must not read as 'nothing applied'."""
    series = _make_series(tmp_path, ["rt6 hist a"])
    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)
    target = tmp_path / "target"
    _init_repo(target)
    monkeypatch.setattr(apply_patches, "_history_subjects", lambda t: None)
    res = apply_patches.apply_set("carrier", target, check=False)
    assert res["ok"] is False and "history" in res["error"], res


# ── RT-6b (t_51525ca7): a failed check must NAME its own reason ──────────────
# bootstrap.sh used to run `--check 2>/dev/null` and blame one warn on every
# failure — "already patched, or upstream drifted". After RT-6 an
# already-applied patch checks GREEN, so a failure is ALWAYS a named fault
# (unknown set, missing patch dir, non-git target, unreadable history) or a
# named drifting patch. explain_failure turns the result dict into those
# lines, and main() writes them to stderr beside the machine JSON.


def test_explain_failure_silent_when_ok():
    assert apply_patches.explain_failure({"ok": True, "patches": []}) == []


def test_explain_failure_names_top_level_fault():
    lines = apply_patches.explain_failure(
        {"ok": False, "error": "patch directory not found: /x"})
    assert lines == ["fault: patch directory not found: /x"]


def test_explain_failure_names_only_the_drifting_patch():
    res = {"ok": False, "mode": "check", "patches": [
        {"patch": "0001-a.patch", "applies": True, "already": True},
        {"patch": "0014-b.patch", "applies": False,
         "error": "error: patch failed: f.txt:1"},
    ]}
    lines = apply_patches.explain_failure(res)
    assert len(lines) == 1, lines
    assert lines[0].startswith(
        "0014-b.patch does not apply against current upstream:")
    assert "error: patch failed: f.txt:1" in lines[0]
    assert "0001-a.patch" not in lines[0]  # the green sibling earns no blame


def test_explain_failure_covers_apply_mode_and_unnamed_failure():
    lines = apply_patches.explain_failure(
        {"ok": False, "mode": "apply", "patches": [
            {"patch": "0002-c.patch", "applied": False, "error": "does not match"}]})
    assert lines == ["0002-c.patch failed to apply: does not match"]
    # An ok:false with no recorded cause is reported honestly, not dressed up.
    assert apply_patches.explain_failure({"ok": False}) == [
        "failure reported with no named cause — re-run the --check and read "
        "its full output"]


def test_main_drift_reason_reaches_stderr_beside_json(tmp_path, monkeypatch,
                                                      capsys):
    """RT-6b end-to-end: an applied 0001-equivalent + a drifting later patch
    is the exact post-1047 state the old either/or blurred. The check must
    exit 1, keep stdout parseable JSON, and name the drifting patch on
    stderr — never the applied one."""
    import json
    series = _make_series(tmp_path, ["rt6b applied one", "rt6b drift two"])
    first = tmp_path / "first"
    first.mkdir()
    (first / series[0].name).write_text(series[0].read_text())
    monkeypatch.setitem(apply_patches.SETS, "carrier", first)
    target = tmp_path / "target"
    _init_repo(target)
    assert apply_patches.apply_set("carrier", target, check=False)["ok"] is True
    # 0001-equivalent now sits in history; upstream moves g1 out from under
    # the second patch — 'already applied' is TRUE for one, drift is REAL
    # for the other, and only the second is missing.
    (target / "g1.txt").write_text("conflicting upstream content\n")
    _git(target, "commit", "-aqm", "upstream moved g1")
    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)

    rc = apply_patches.main(
        ["--target", str(target), "--set", "carrier", "--check"])
    cap = capsys.readouterr()
    assert rc == 1
    assert json.loads(cap.out)["ok"] is False   # stdout contract intact
    assert cap.err.startswith("apply_patches: ")
    assert series[1].name in cap.err            # the drifting patch is NAMED
    assert "does not apply against current upstream" in cap.err
    assert series[0].name not in cap.err        # the applied sibling: no blame


# ── RFC2047 (t_4868e44a): the subject derivation must decode encoded-words ───
# 0020's Subject: is UTF-8 encoded (em-dash), so a raw-join patch_subject()
# derives `=?UTF-8?q?...` text, the _already_applied prefix match never fires,
# and a SECOND full apply pass re-attempts 0020 and dies (`git am: already
# exists in index`). Measured on the clean-v1.1.1 proof tree (t_a3a7750f):
# pass 1 ok:true applied_count 14; pass 2 ok:false failed_on 0020.


def test_patch_subject_decodes_mime_encoded_subjects(tmp_path):
    """A format-patch artifact whose Subject: git MIME-encoded (non-ASCII
    subject) must yield the DECODED subject — what `git log --format=%s`
    shows after the am."""
    subj = "fix(ridge): fold — but never clip"
    series = _make_series(tmp_path, [subj])
    raw = series[0].read_text()
    # Precondition: git really encoded the Subject (else this proves nothing).
    assert "=?UTF-8?" in raw.split("Subject:")[1][:200]
    assert apply_patches.patch_subject(series[0]) == subj


def test_second_full_apply_skips_mime_subject_patch(tmp_path, monkeypatch):
    """The 0020 failure in miniature: a MIME-subject patch applied once must
    be recognized as already-in-history on the second pass, not re-am'd."""
    series = _make_series(tmp_path, ["carrier — mime one", "carrier two"])
    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)
    target = tmp_path / "target"
    _init_repo(target)
    assert apply_patches.apply_set("carrier", target, check=False)["ok"] is True

    res = apply_patches.apply_set("carrier", target, check=False)
    assert res["ok"] is True, res
    assert res["applied_count"] == 0, res


def test_carrier_0020_subject_matches_git_am_derivation(tmp_path):
    """Pin 0020 against git's OWN derivation (mailinfo is the header decoder
    git am runs): a drift between the two re-opens the second-pass bug on the
    real carrier set — the only place 0020's exact folding shape exists."""
    p = next((p for p in apply_patches.list_patches("hermes")
              if p.name.startswith("0020-")), None)
    assert p is not None, "0020 dropped from the carrier set"
    # Real file paths, not /dev/null, so nothing is swallowed by the OS.
    r = subprocess.run(["git", "mailinfo",
                        str(tmp_path / "msg.txt"), str(tmp_path / "patch.diff")],
                       stdin=open(p, "rb"), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    # mailinfo prints its Author:/Subject: derivation on STDOUT (measured);
    # the msg/patch content itself goes to the two file args.
    git_subject = next(
        line[len("Subject:"):].strip()
        for line in r.stdout.splitlines() if line.startswith("Subject:"))
    derived = apply_patches.patch_subject(p)
    assert derived == git_subject, f"derived {derived!r} != git {git_subject!r}"


def test_main_fault_reason_reaches_stderr(tmp_path, monkeypatch, capsys):
    """A FAULT (here: non-git target) reads differently from drift: the
    stderr line says 'fault:' + the script's own words."""
    import json
    series = _make_series(tmp_path, ["rt6b fault a"])
    monkeypatch.setitem(apply_patches.SETS, "carrier", series[0].parent)
    plain = tmp_path / "plain"
    plain.mkdir()
    rc = apply_patches.main(
        ["--target", str(plain), "--set", "carrier", "--check"])
    cap = capsys.readouterr()
    assert rc == 1
    assert "fault:" in cap.err and "not a git checkout" in cap.err
    assert json.loads(cap.out)["ok"] is False


# ── the checkout fallback stays pinned to the shipped patch (t_4d99f345) ─────

def test_carrier_0021_fallback_matches_the_shipped_patch_subject():
    """CARRIER_0021_SUBJECT is the ONLY way an installed payload (no patches/
    folder) can name the gate carrier, and a runtime check cannot re-derive it.
    So the derivation is pinned HERE, against the file the repo does ship:
    reword the 0021 Subject and this fails the suite instead of silently
    blinding both doctor rows."""
    hermes_set = apply_patches.SETS["hermes"]
    carrier = sorted(hermes_set.glob("0021-*.patch"))
    assert len(carrier) == 1, f"expected exactly one 0021 carrier, got {carrier}"
    subject = apply_patches.patch_subject(carrier[0])
    assert subject is not None and subject.startswith(
        apply_patches.CARRIER_0021_SUBJECT)
    # The fallback is a PREFIX, and it must not be so short that another
    # carrier could satisfy it (a prefix every subject shares would turn the
    # lock row green on any dispatch-related commit).
    others = [apply_patches.patch_subject(p)
              for p in sorted(hermes_set.glob("*.patch")) if p != carrier[0]]
    assert not any((o or "").startswith(apply_patches.CARRIER_0021_SUBJECT)
                   for o in others)

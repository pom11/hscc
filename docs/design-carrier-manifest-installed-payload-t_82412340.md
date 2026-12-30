# Design note — carrier manifest for the installed payload (t_82412340)

## The gap

`hscc-bootstrap/doctor_hermes_runtime.check_runtime_pin` decides the
`hermes runtime pin` row from two facts:

1. the pinned upstream tag (`hscc-bootstrap/runtime-versions.json`), and
2. the carrier MANIFEST — the derived `Subject:` of every
   `patches/hermes/*.patch`, via `apply_patches.patch_subjects`.

PR #1208 (t_782a7562) moved the verdict onto the pin's ANCESTRY plus the
commit SET above it, and added the face "a commit above the pin that is not a
carrier patch". That face is deliberately skipped when the manifest is
unreadable, because with only the single named `CARRIER_0021_SUBJECT` the row
cannot tell a carrier commit from a foreign one.

The problem is WHERE the manifest lives. The deployed tree is a fan-out of
`install_payload.DEFAULT_PAYLOAD`, and `patches/` is not in that roster —
while `runtime-versions.json` IS, because it sits inside `hscc-bootstrap`.
So the installed row has the pin and has no manifest, i.e. exactly the
half-blind posture above, on every installed machine:

    <plugins>/hscc-bootstrap/runtime-versions.json   ships
    <plugins>/patches/hermes/*.patch                 does not

`check_runtime_pin`'s default manifest path is `here.parent/patches/hermes`,
which for the deployed row is `<plugins>/patches/hermes` — a directory that
does not exist. Result: a runtime that has quietly pulled upstream commits
above the pin stays GREEN on the installed payload, reporting only "N other
commit(s) above the pin are UNVERIFIED here".

## Options weighed

**Option 2 — read the manifest from the source checkout at runtime.** Rejected.
It needs a second, independent resolution of "where the payload came from"
(the only candidates are an env var no installer guarantees, a marker nobody
writes, or the `REPO_ROOT`/`__file__`-parent convention — and the
`__file__`-parent of the DEPLOYED `hscc-bootstrap` IS `<plugins>`, which is
the blind spot itself). A resolution path that is right only when someone
happened to export a variable is a row that goes quietly blind again, which
is the class of bug this card exists to close. It also adds a runtime read of
an arbitrary operator directory to a doctor row that is otherwise strictly
about the runtime checkout.

**Option 3 — ship `patches/` itself.** Rejected as needlessly heavy: 15
`.patch` files / ~186 KB copied into every profile home, and the doctor
never needs the bodies — it needs the subject list. More payload for zero
added signal.

**Option 1 — emit a derived subject manifest next to the payload at install
time (CHOSEN).** `install_payload` already knows both sides of the problem:
it has the repo (which carries `patches/hermes/*.patch`) and it has the
destination root (`<plugins>` / `<plugins>` for each profile). It writes one
file, `<plugins>/patches/hermes/subjects.txt`, derived by the SAME function
the row reads (`apply_patches.patch_subjects`) — never a hand-maintained
copy. `check_runtime_pin`'s existing default manifest path now resolves, and
the row's existing detail already names that path, so "which surface did it
read" needs no new vocabulary.

## Rules the chosen shape has to respect

1. **One derivation.** The emitted list is literally
   `apply_patches.patch_subjects(<source>/patches/hermes)`. A
   `subjects.txt` that drifts from the `.patch` series is the 2.5-cutover
   class of bug, so a test pins the emission against the repo's own series.
2. **Never fabricate.** If the SOURCE has no `.patch` files (a payload
   re-installing from a deployed tree), emit NOTHING. An empty manifest would
   read as "zero carriers" and green the row; an ABSENT manifest keeps
   today's honest green-with-count (`N other commit(s) … UNVERIFIED`).
3. **Fixed point + no phantom drift.** The manifest is a derived sidecar the
   repo does not ship, so the two deployed-vs-payload comparisons
   (`_deployed_matches_payload`, `_detect_entry_drift`) must not treat it as
   a difference, or every bootstrap would cry drift on its own derived file.
   It is written only when absent or different, so re-runs converge with no
   mtime churn.
4. **Honest when it cannot write.** A failed write is reported in the
   summary (`carrier_manifest: {error: …}`) with the error — never a silent
   success. The next doctor pass then reads the surface honestly either way.
   The CLI keeps its existing exit code (it already prints a summary and
   exits 0 with `missing` entries listed; a non-zero on one derived sidecar
   would abort a whole fan-out install for a permissions quirk). The
   detection of "this machine is still manifest-blind" stays where it
   belongs — the doctor row, which reports it on every pass.

## The one seam this actually needed

Giving the payload a manifest is only half of it: the reader had to be able
to see it. `check_runtime_pin` reads the series through
`apply_patches.patch_subjects`, which understood only `.patch` BODIES — so a
directory holding just `subjects.txt` still derived "no carriers", i.e. the
same blindness. The fix is inside that ONE function: when a directory has no
`.patch` files it falls back to the emitted manifest
(`read_emitted_subjects`), and a directory with neither answer stays `[]`.

That keeps a single predicate for both surfaces — the checkout and the
deployed tree — which is the property `patch_subjects` exists to protect (the
writer's "already applied, skip" and the row's green/red are the same
call). Adding a second reader on the payload side would have re-opened the
drift this card is about: a manifest read by a different rule than it was
written by is a manifest that can silently disagree.

Three shapes fall out of it, all pinned by tests:

* an emitted manifest that EXISTS but cannot be read raises (it does not
  return `[]`), so a read fault can never be read as a verified empty
  series. The fault is pinned with a mode-000 FILE, injected identically
  on both OSes (a chmod'd DIRECTORY is not portable: macOS answers
  `is_file()` False and takes the absent arm, Linux's stat raises —
  review r1); and the row-level half is pinned separately —
  `check_runtime_pin` converts that raise into a FAIL naming the surface,
  because a doctor row may be red, may be UNVERIFIED, may not be a
  traceback escaping the run;
* the writer seeds only from `.patch` bodies, so a pass whose SOURCE is a
  deployed tree emits nothing rather than re-emitting the manifest it just
  read — a self-perpetuating manifest would outlive the carrier series it
  describes.

## Deliberately NOT done here

The row's own CHECKS are unchanged: it still cannot tell a carrier from a
foreign commit without a manifest, and it still says so. This card
removes the reason it lacked a manifest, and (review r1) adds the one
posture fix: three shapes stay distinct, each with its tests — a
manifest genuinely ABSENT keeps the honest green-with-count, a PRESENT
one verifies exactly like a checkout, and a present-but-UNREADABLE one
is an honest fail (certifying "UNVERIFIED, green" about a file that is
there and locked away would be the silent pass by another name).

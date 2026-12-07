#!/bin/bash
# theme_write_publishes_check.sh — the #861 HOLD, made un-regressable.
#
# SUBJECT: AppThemeState (Sources/HSCC/Views/Theme.swift) and the one call site
# that persists a theme (AppThemeSelection.save).
#
# WHY an executable gate and not a grep. The HOLD was behavioural: picking
# Paper inside the app persisted the choice and applied nothing until the next
# foreground entry, because persisting (AppThemeSelection.save) and applying
# (an injected root setter) were TWO calls a caller had to pair. A grep can
# check that a pairing exists today; it cannot check that the pairing is
# REQUIRED. So this harness compiles the real Theme.swift and RUNS the write,
# then asserts that the published value moved with it — no relaunch, no
# foreground entry, no re-read in between.
#
# What it proves, in order:
#   1  the write publishes: select() stores the choice AND moves the published
#      value, synchronously, from one call;
#   2  the scheme the window is given is DERIVED from that published value, so
#      one write moves both — and only Paper is light;
#   3  no polling, no notification observer: a raw AppThemeSelection.save from
#      OUTSIDE select() deliberately does NOT move the published value;
#   4  the one named thing that does: refreshFromSelection(), the foreground
#      re-read, which is why that hook stays and why it stays a CALL into this
#      mechanism rather than a second writer standing beside it.
# Then four structural legs, because behaviour alone would not stop the write
# path from splitting back into two.
#
# Writes the REAL App Group suite (that pairing IS the claim — a stub suite
# would assert nothing about where an extension actually looks). It prints the
# value it found there, restores it, and asserts the restore as its own check.
#
# Compiles the REAL Theme.swift, not model_decode_check's ThemeStub.swift,
# which would replace the subject: a rename or a signature change then fails
# here at compile time instead of rotting into a stale grep.
#
# Runs on macOS only: there is no iOS-simulator runtime here, and the driven
# logic — a selection, a publication, a defaults write — is all Foundation and
# Combine, with SwiftUI only for the derived ColorScheme.
#
# Usage: scripts/theme_write_publishes_check.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?)" >&2; exit 1; }
command -v swiftc >/dev/null 2>&1 || { echo "error: swiftc not found" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

real_sources=(
  Sources/HSCC/Views/Theme.swift
  Sources/Shared/SharedModels.swift
  Sources/Shared/SharedStore.swift
  Sources/Shared/WidgetSurfaceKind.generated.swift
)
for f in "${real_sources[@]}"; do
  [ -f "$f" ] || { echo "FAIL: subject source missing: $f" >&2; exit 1; }
done

# Quoted delimiter on purpose: the Swift body carries string interpolation and
# needs no shell expansion, so nothing in it can be spliced away at run time.
cat > "$TMP/main.swift" <<'SWIFT'
import Foundation
import Combine
// SwiftUI for one thing: ColorScheme, the value the window is handed. Naming it
// is the point — the check below compares against the real case, not a bool.
import SwiftUI

var failures = 0
func check(_ name: String, _ ok: Bool, _ detail: String = "") {
    if ok {
        print("ok: \(name)")
    } else {
        print("FAIL: \(name)\(detail.isEmpty ? "" : " — " + detail)")
        failures += 1
    }
}

let themeKey = AppGroup.themeKey
let suite = UserDefaults(suiteName: AppGroup.suiteName)
func stored() -> String? { suite?.string(forKey: themeKey) }

// The suite-restore contract, printed first so a hand can recover even if this
// process dies mid-run.
let prior = stored()
print("suite \(AppGroup.suiteName) key \(themeKey) held: \(prior ?? "<unset>")")

func restoreSuite() {
    if let prior {
        suite?.set(prior, forKey: themeKey)
    } else {
        suite?.removeObject(forKey: themeKey)
    }
    suite?.synchronize()
    check("the pre-existing stored selection was restored", stored() == prior,
          "now \(stored() ?? "<unset>")")
}

func verdict() -> Int32 {
    restoreSuite()
    if failures > 0 {
        print("theme_write_publishes_check: FAILED (\(failures) harness finding(s))")
        return 1
    }
    print("theme_write_publishes_check: harness PASSED")
    return 0
}

// CHECK 1: an unset device reads the shipped default — never nil, never a
// crash. This is also the baseline the published value must agree with.
suite?.removeObject(forKey: themeKey)
check("unset selection reads the shipped default",
      AppThemeSelection.current() == AppTheme.defaultValue,
      "got \(AppThemeSelection.current().rawValue)")

let published = AppThemeState.shared
check("published value starts at the stored selection",
      published.theme == AppThemeSelection.current(),
      "published \(published.theme.rawValue) vs stored \(AppThemeSelection.current().rawValue)")

// A publication counter on the real objectWillChange. This is what a SwiftUI
// view holding the object sees, so counting it measures the re-render rather
// than asserting one.
final class Counter {
    var n = 0
}
let counter = Counter()
let cancellable = published.objectWillChange.sink { _ in
    counter.n += 1
}

// CHECK 2 — THE HOLD, in two halves from ONE call.
let before = counter.n
published.select(.paper)
check("select published the new theme with no re-read in between",
      published.theme == .paper,
      "published \(published.theme.rawValue)")
check("select persisted to the key every extension reads",
      stored() == AppTheme.paper.rawValue,
      "suite holds \(stored() ?? "<unset>")")
check("the write published to its observers",
      counter.n > before,
      "objectWillChange fired \(counter.n - before) time(s)")

// CHECK 3: the window scheme is a derived value, so it cannot lag the write,
// and the five-theme rule holds for every case, not just the one tapped.
check("the derived scheme followed the write",
      published.theme.preferredColorScheme == AppTheme.paper.preferredColorScheme)
let light = AppTheme.allCases.filter { $0.isLight }.map { $0.rawValue }
check("only Paper is a light theme",
      light == ["paper"],
      "light themes: \(light.joined(separator: ", "))")
for theme in AppTheme.allCases {
    published.select(theme)
    let wantLight = theme.isLight
    let isLight = published.theme.preferredColorScheme == ColorScheme.light
    check("scheme follows \(theme.rawValue): \(wantLight ? "light" : "dark")",
          isLight == wantLight)
}

// CHECK 4 — no polling, no notification observer, asserted as an ABSENCE with
// teeth: a selection written by a different code path must NOT leak into the
// published value by observation or by a timer. If this ever stops holding,
// the mechanism has grown a second, silent input — the thing the card
// ruled out ("no polling, no notification soup").
published.select(.ember)
AppThemeSelection.save(.midnight)
check("a foreign write does NOT publish on its own",
      published.theme == .ember,
      "published \(published.theme.rawValue) after an out-of-band save")
check("a foreign write IS stored (so the miss is a publish gap, not a lost write)",
      stored() == AppTheme.midnight.rawValue,
      "suite holds \(stored() ?? "<unset>")")

// CHECK 5 — and the ONE named thing that closes that gap.
published.refreshFromSelection()
check("refreshFromSelection adopts the foreign write",
      published.theme == .midnight,
      "published \(published.theme.rawValue)")

cancellable.cancel()
exit(verdict())
SWIFT

echo "== compiling the real Theme.swift + SharedStore.swift into a harness =="
if ! swiftc -sdk "$SDK" -target arm64-apple-macos14.0 \
     -o "$TMP/harness" "${real_sources[@]}" "$TMP/main.swift" 2> "$TMP/compile.err"; then
  echo "FAIL: harness did not compile" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi
if [ -s "$TMP/compile.err" ]; then
  echo "FAIL: the harness compile produced diagnostics" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi

echo "== running the harness (it writes and restores the real App Group suite) =="
"$TMP/harness" || exit 1

# ---------------------------------------------------------------------------
# Structural legs. These are NOT redundant with the harness: the harness runs
# the write path, and these keep it the ONLY write path.
# ---------------------------------------------------------------------------
grepfail=0
gfail() { echo "FAIL: $1" >&2; grepfail=$((grepfail + 1)); }
grepok() { echo "ok: $1"; }

# (A) One persist site. `AppThemeSelection.save(` counted over all Swift
# sources: the enum's own declaration is `static func save`, so every match IS
# a call site. More than one, or one outside select, means a caller can again
# store a theme the running app never applies.
calls=$(grep -rn --include=*.swift 'AppThemeSelection\.save(' Sources/ || true)
n=$(printf '%s' "$calls" | grep -c . || true)
if [ "$n" -eq 1 ] && printf '%s' "$calls" | grep -q 'Views/Theme.swift'; then
  grepok "exactly one persist call site, inside Theme.swift (n=$n)"
else
  gfail "expected exactly one AppThemeSelection.save call site in Views/Theme.swift, found $n:"
  printf '%s\n' "$calls" >&2
fi

# (B) The removed mechanism stays removed, in EITHER app. The macOS host was
# given its own app-root copy plus an injected setter by t_2afea412 and a clean
# rebase kept both, so a leg that scanned only ios-app would have watched a
# non-compiling branch go green. Word-anchored: a bare substring grep reads
# true on a renamed setter, which would be a claim about nothing.
setters=""
for root in Sources ../macos-app/Sources; do
  if [ ! -d "$root" ]; then
    gfail "source root $root is gone — this leg would pass on nothing"
    continue
  fi
  hits=$(grep -rn --include=*.swift -E 'setAppTheme([^A-Za-z0-9_|]|$)' "$root" || true)
  setters="${setters}${hits}"
done
if printf '%s' "$setters" | grep -q .; then
  gfail "an environment setter for the theme came back — the write path is a pair again:"
  printf '%s\n' "$setters" >&2
else
  grepok "no setAppTheme environment setter in either app's sources"
fi

# (C) The mechanism itself carries no notification, timer or KVO input. Sliced
# by the class declaration so the claim is about AppThemeState, not about the
# 1000-line file that holds it.
body=$(awk '/^final class AppThemeState/,/^}$/' Sources/HSCC/Views/Theme.swift)
if [ -z "$body" ]; then
  gfail "AppThemeState is no longer a top-level final class — the slice is stale, re-point this leg"
else
  noise=$(printf '%s\n' "$body" | grep -vE '^[[:space:]]*//' \
          | grep -cE 'NotificationCenter|scheduledTimer|addObserver|KVO|Timer\(' || true)
  if [ "$noise" -eq 0 ]; then
    grepok "AppThemeState names no notification, timer or KVO input (n=$noise)"
  else
    gfail "AppThemeState grew a polling/notification input ($noise line(s)) — the card ruled those out"
    printf '%s\n' "$body" | grep -vE '^[[:space:]]*//' | grep -nE 'NotificationCenter|scheduledTimer|addObserver|KVO|Timer\(' >&2
  fi
fi

# (D) The root view reads the observable for BOTH consumers: the themed-view
# value and the window scheme. If either reverts to its own copy, a write
# publishes to one and not the other, which is the HOLD wearing a different
# name. Anchored on the modifier, not on a bare identifier.
root=Sources/HSCC/HSCCApp.swift
# Anchored on the VALUE each consumer is handed, not on the environment key: a
# Swift keypath carries a literal backslash, and a pattern written without it
# would fail on correct code.
if grep -Eq 'appTheme, themeState\.theme\)' "$root"; then
  grepok "the themed-view value is derived from themeState.theme"
else
  gfail "$root injects an appTheme that is not themeState.theme — a themed surface could lag the write"
fi
if grep -Eq 'preferredColorScheme\(themeState\.theme\.preferredColorScheme\)' "$root"; then
  grepok "the window scheme is derived from the same themeState.theme"
else
  gfail "$root gives the window a scheme that is not themeState.theme — the two readers would disagree"
fi
# @State with a word boundary: @StateObject is the ONE legal copy here, so a
# prefix match would refuse the file's own correct line.
if grep -Eq '^[[:space:]]*@State[^A-Za-z].*([Aa]ppTheme|theme)' "$root"; then
  gfail "$root keeps a second @State copy of the theme — two sources of truth again:"
  grep -En '^[[:space:]]*@State[^A-Za-z].*([Aa]ppTheme|theme)' "$root" >&2
else
  grepok "no second @State theme copy at the root"
fi

if [ "$grepfail" -gt 0 ]; then
  echo "theme_write_publishes_check: FAILED ($grepfail structural finding(s))" >&2
  exit 1
fi
echo "theme_write_publishes_check: PASSED"

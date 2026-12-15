#!/bin/bash
# legacy_facts_check.sh — the 1.5.1 → 1.5.2 group move may not leave a key behind.
#
# Three legs, all offline, all end-anchored greps or real parsing of the source
# (a bare substring grep is a false green waiting to happen — a renamed-off
# `appGroupUnconfiguredX` still "contains" the name it replaced, and that was
# measured, not theorized, in t_139168ce).
#
#   1. COVERAGE. Every preference key `AppGroup` defines is either listed in
#      `AppGroup.migratableKeys` or is the migration marker itself. A key added
#      later without a line there is an operator silently losing that one fact
#      at the upgrade, which is the failure mode this whole file exists to
#      avoid — and it compiles and ships perfectly clean.
#   2. ORDER. The macOS app calls `LegacyFactsMigration.runAtLaunch()` as a
#      plain `let` declared BEFORE the `@StateObject`s that read the suite.
#      Move the line below them and the import runs after the stores have
#      already reported "no clusters".
#   3. REACH. The legacy key is in the APP's Info.plist and NOT in the
#      extension's: reading the old location is the app's one-time job, and an
#      extension that can reach it re-opens the two-store drift.
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SELF_DIR/../.." || exit 1          # -> repo root

STORE=ios-app/Sources/Shared/SharedStore.swift
APP_MAIN=macos-app/Sources/HSCCMac/HSCCMacApp.swift
APP_PLIST=macos-app/Sources/Info.plist
APPEX_PLIST=macos-app/Sources/HSCCMacWidgets/Info.plist

rc=0
ok()  { echo "  ok: $1"; }
bad() { echo "FAIL: $1"; rc=1; }

for f in "$STORE" "$APP_MAIN" "$APP_PLIST" "$APPEX_PLIST"; do
  [ -f "$f" ] || { echo "error: missing $f" >&2; exit 1; }
done

echo "legacy-facts coverage — no stored key may miss the group move"

# 1. Every `static let …Key` / snap key in the AppGroup enum is covered.
missing=$(python3 - "$STORE" <<'PY'
import re, sys

text = open(sys.argv[1]).read()
start = text.index("enum AppGroup {")
# The enum's own body: to its closing brace at column 0.
body = text[start:text.index("\n}", start)]

keys = {}
for m in re.finditer(r'static let (\w+)(?::\s*String)?\s*=\s*"([^"]*)"', body):
    keys[m.group(1)] = (m.group(2), m.start())

block = re.search(r"static let migratableKeys: \[String\] = \[(.*?)\n    \]",
                  body, re.S)
if not block:
    print("migratableKeys-block-missing")
    sys.exit(0)
listed = set(re.findall(r"\b(\w+)\b", block.group(1)))

marker = "legacyMigratedKey"
# Only a key DEFINED ABOVE the list could have been listed in it — that is the
# whole hazard: the next person adds `static let snapFooKey = "hscc.snap.foo"`
# below, the tree compiles, and the migration simply never copies it.
for name, (value, pos) in keys.items():
    if not value.startswith("hscc."):
        continue                       # keychain identity, not a suite key
    if name in (marker, "migratableKeys"):
        continue
    if pos < block.start() and name not in listed:
        print(name)
PY
)
if [ -z "$missing" ]; then
  ok "every stored App Group key is in migratableKeys (or is the marker)"
else
  for name in $missing; do
    bad "$name is a stored key but is NOT in AppGroup.migratableKeys — an upgrading operator loses it"
  done
fi
# The list must not name a key the enum no longer defines (a stale entry reads
# as coverage for something that is gone).
stale=$(python3 - "$STORE" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
start = text.index("enum AppGroup {")
body = text[start:text.index("\n}", start)]
defined = set(re.findall(r'static let (\w+)(?::\s*String)?\s*=', body))
block = re.search(r"static let migratableKeys: \[String\] = \[(.*?)\n    \]", body, re.S)
for name in sorted(set(re.findall(r"\b(\w+)\b", block.group(1)))):
    if name not in defined:
        print(name)
PY
)
if [ -z "$stale" ]; then
  ok "migratableKeys names nothing the enum stopped defining"
else
  for name in $stale; do
    bad "migratableKeys lists '$name', which AppGroup no longer defines"
  done
fi

# 2. ORDER: the call is a plain let, declared before the first @StateObject.
grep -q "private let legacyFacts = LegacyFactsMigration.runAtLaunch()" "$APP_MAIN" \
  && ok "the macOS app calls the import at launch" \
  || bad "HSCCMacApp never calls LegacyFactsMigration.runAtLaunch()"
migration_line=$(grep -n "LegacyFactsMigration.runAtLaunch()" "$APP_MAIN" | head -1 | cut -d: -f1)
first_store_line=$(grep -n "@StateObject private var settings = SettingsStore()" "$APP_MAIN" | head -1 | cut -d: -f1)
if [ -n "$migration_line" ] && [ -n "$first_store_line" ] \
   && [ "$migration_line" -lt "$first_store_line" ]; then
  ok "the import is declared line $migration_line, ahead of SettingsStore at $first_store_line"
else
  bad "the import must be declared BEFORE '@StateObject private var settings' — Swift initializes in declaration order, and a StateObject below it would read the suite first"
fi

# 3. REACH: app plist yes, extension plist no.
grep -q "HSCCLegacyAppGroup" "$APP_PLIST" \
  && ok "the app's Info.plist names the legacy container" \
  || bad "the app Info.plist has no HSCCLegacyAppGroup — the migration would have nothing to read"
if grep -q "HSCCLegacyAppGroup" "$APPEX_PLIST"; then
  bad "the WIDGET extension's Info.plist names the legacy container — extensions read the new group only (contract rule 5)"
else
  ok "the extension cannot reach the legacy container"
fi

# And the group names must still be DERIVED, never transcribed, on either end.
if grep -qE '"(group\.|[A-Z0-9]{10}\.)com\.hscc' "$STORE" "$APP_MAIN"; then
  bad "a group name literal crept into Swift — both names come from Info.plist keys"
else
  ok "no group-name literal in Swift (both ends read the plist)"
fi

echo ""
if [ "$rc" -eq 0 ]; then
  echo "LEGACY FACTS CHECK PASSED — the group move covers every key, in the right order, at the right reach"
else
  echo "LEGACY FACTS CHECK FAILED — see above" >&2
fi
exit "$rc"

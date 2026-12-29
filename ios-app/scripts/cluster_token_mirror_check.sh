#!/bin/bash
# cluster_token_mirror_check.sh — prove the legacy-token mirror law by
# EXECUTING the real SettingsStore against an in-memory KeychainStore stub.
#
# Law (audit PR 1067 F-3): the legacy bare `api-token` Keychain item is a
# MIRROR of the ACTIVE cluster's secret — it must never point at a different
# cluster than the published host does. Two reachable states broke it:
#   * a save/switch to a cluster whose per-cluster token is absent or whose
#     Keychain write FAILED (a failure SettingsStore already surfaces as
#     `tokenSaveFailure`): the OLD code had no else branch, so the previous
#     cluster's secret stayed published next to the new host — widgets,
#     Live Activities and the menu-bar app then sign the NEW host with the
#     OLD token and 401 forever;
#   * deleting EVERY cluster cleared host/port/fallbacks but left the bearer
#     secret standing with no cluster behind it.
#
# No Keychain, no network, no live API. The App Group UserDefaults keys it
# touches are snapshotted and restored by the harness.
#
# Usage: ios-app/scripts/cluster_token_mirror_check.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?)" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo "compiling real SettingsStore + SharedStore + StateCache + mirror harness..."
if ! xcrun --sdk "$SDK" swiftc -parse-as-library -o "$TMP/check" \
     Sources/HSCC/SettingsStore.swift \
     Sources/Shared/SharedStore.swift \
     Sources/HSCC/StateCache.swift \
     Sources/HSCC/Models.swift \
     Sources/Shared/SharedModels.swift \
     Sources/Shared/WidgetSurfaceKind.generated.swift \
     Sources/HSCC/APIError.swift \
     scripts/model_decode_check/ThemeStub.swift \
     scripts/cluster_token_mirror_check/main.swift \
     2>"$TMP/compile.err"; then
  echo "FAIL: compile error — see below" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi
[ -s "$TMP/compile.err" ] && cat "$TMP/compile.err" >&2

"$TMP/check"
rc=$?
echo ""
if [ "$rc" = "0" ]; then
  echo "cluster token-mirror law PASS"
else
  echo "cluster token-mirror law FAIL (rc=$rc)"
fi
exit $rc

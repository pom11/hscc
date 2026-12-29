#!/bin/bash
# client_failover_check.sh — prove the AUDIT-swift-apps (PR 1067) client laws
# by EXECUTING the committed sources.
#
# What is proven (all against a stub URLProtocol — no network, no Keychain,
# no live API):
#   F-1  HSCCClient walks the W20 failover contract exactly like
#        WidgetDataClient: 404/5xx fail over and never pin; 401/403 stop the
#        loop; an HTTP answer is REACHABLE (no false unreachable alarm).
#   F-2  per-resource id-path reads (card detail / review detail / diff /
#        chat poll) never enter the 40-entry StateCache; the reads that have
#        read-back consumers (project detail, canonical paths, single-shot
#        query reads) keep caching, and a `before` page never clobbers.
#   F-4  a mutating request is never re-issued to the next address: a POST
#        transport timeout or 5xx stops the loop and surfaces honestly; only
#        a 404 (route absent ⇒ cannot have run) may move on. A POST keeps its
#        own timeout — the 4 s per-attempt read cap never clamps it.
#
# What it compiles (all real, nothing redeclared):
#   Sources/HSCC/HSCCClient.swift        (subject: send + get + post)
#   Sources/HSCC/StateCache.swift        (the last-known-state store)
#   Sources/HSCC/ConnectionMonitor.swift (the passive banner machine)
#   Sources/Shared/SharedStore.swift     (HostFailover — the shared loop)
#   Sources/HSCC/Models.swift, SharedModels.swift,
#   Sources/Shared/WidgetSurfaceKind.generated.swift,
#   Sources/HSCC/APIError.swift
#   scripts/model_decode_check/ThemeStub.swift (UI token shim)
# plus scripts/client_failover_check/main.swift (StubTransport + assertions).
#
# Offline and deterministic: fixtures only. The one App Group key it writes
# (last-working) is a documented host and is cleared at the end.
#
# Usage: ios-app/scripts/client_failover_check.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?)" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo "compiling real HSCCClient + HostFailover + StateCache + monitor + law harness..."
if ! xcrun --sdk "$SDK" swiftc -parse-as-library -o "$TMP/check" \
     Sources/HSCC/HSCCClient.swift \
     Sources/HSCC/StateCache.swift \
     Sources/HSCC/ConnectionMonitor.swift \
     Sources/Shared/SharedStore.swift \
     Sources/HSCC/Models.swift \
     Sources/Shared/SharedModels.swift \
     Sources/Shared/WidgetSurfaceKind.generated.swift \
     Sources/HSCC/APIError.swift \
     scripts/model_decode_check/ThemeStub.swift \
     scripts/client_failover_check/main.swift \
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
  echo "client failover/cache laws PASS"
else
  echo "client failover/cache laws FAIL (rc=$rc)"
fi
exit $rc

#!/bin/bash
# app_group_covered_check.sh — refuse to ship an App Group nothing grants.
#
# Two modes, one rule (the rule lives in app_group_covered.py, so a release
# and this gate can never disagree about what "covered" means):
#
#   no arguments .............. hermetic self-test. Writes fixture entitlement
#                               and profile plists into a temp dir and asserts
#                               the checker's exit code on each, RED first. Runs
#                               in CI's offline-gate glob: no bundle, no
#                               signing identity, no network.
#   --app <path.app> --team T .. verify a STAGED bundle for real: the app and
#                               every embedded .appex, their signed
#                               entitlements, their embedded profiles.
#                               release.sh step 4 calls this and stops there.
#
# Why a gate at all (t_b53d1281): apps 1.5.1 entitled both macOS targets to
# the iOS-style `group.com.hscc.ios` and shipped. The signature verified, the
# notarization passed, the build was clean — and the container simply did not
# exist, because a Team Direct profile carrying no application-groups entry
# does not grant one. Only the operator's blank widgets said so.
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$SELF_DIR/app_group_covered.py"
[ -f "$PY" ] || { echo "error: $PY missing" >&2; exit 1; }

TEAM_DEMO="TEAMID123AB"

rc=0
ok()  { echo "  ok: $1"; }
bad() { echo "FAIL: $1"; rc=1; }

# ---------------------------------------------------------------------------
# --app mode: the real bundle
# ---------------------------------------------------------------------------

if [ "${1:-}" = "--app" ]; then
  shift
  APP="" TEAM=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --app)  APP="${2:-}"; shift 2 ;;
      --team) TEAM="${2:-}"; shift 2 ;;
      *) echo "usage: app_group_covered_check.sh --app <path.app> --team <TEAMID>" >&2; exit 2 ;;
    esac
  done
  [ -d "$APP" ] || { echo "error: no such bundle: $APP" >&2; exit 2; }
  [ -n "$TEAM" ] || { echo "error: --team is required in --app mode" >&2; exit 2; }

  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT
  overall=0
  n=0
  for target in "$APP" "$APP"/Contents/PlugIns/*.appex; do
    [ -d "$target" ] || continue
    n=$((n + 1))
    label=$(basename "$target")
    ents="$TMP/$label.entitlements.plist"
    if ! codesign -d --entitlements - --xml "$target" > "$ents" 2>/dev/null; then
      echo "FAIL $label: cannot read signed entitlements" >&2
      overall=1; continue
    fi
    profile=""
    for candidate in "$target/Contents/embedded.provisionprofile" \
                     "$target/embedded.provisionprofile" \
                     "$target/Contents/Resources/embedded.provisionprofile"; do
      [ -f "$candidate" ] && { profile="$candidate"; break; }
    done
    decoded=""
    if [ -n "$profile" ]; then
      # A .provisionprofile is a CMS-signed plist: decode its payload, do not
      # parse the signature. A profile that will not decode is itself a finding.
      decoded="$TMP/$label.profile.plist"
      if ! security cms -D -i "$profile" > "$decoded" 2>/dev/null; then
        echo "FAIL $label: embedded profile will not decode: $profile" >&2
        overall=1; continue
      fi
    else
      echo "note $label: no embedded provisioning profile — only a team-prefixed group can be granted"
    fi
    args=(--label "$label" --entitlements "$ents" --team "$TEAM")
    if [ -n "$decoded" ]; then
      args+=(--profile "$decoded")
    fi
    if ! python3 "$PY" "${args[@]}"; then
      overall=1
    fi
  done
  [ "$n" -gt 0 ] || { echo "FAIL: no targets found under $APP" >&2; exit 1; }
  if [ "$overall" -ne 0 ]; then
    echo "FAIL: $APP has an App Group entitlement nothing grants (see above)" >&2
  else
    echo "ok: $n target(s) — every entitled App Group is profile-authorized or team-prefixed"
  fi
  exit "$overall"
fi

# ---------------------------------------------------------------------------
# Self-test: the rule, pinned red first
# ---------------------------------------------------------------------------

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# write_plist <path> <group-a> [group-b ...] — a minimal entitlements plist.
write_ents() {
  local path="$1"; shift
  python3 - "$path" "$@" <<'PY'
import plistlib, sys
path, groups = sys.argv[1], sys.argv[2:]
plistlib.dump({"com.apple.security.application-groups": list(groups)}, open(path, "wb"))
PY
}

# write_profile <path> [group ...] — a decoded profile body; zero groups is the
# Team Direct shape the 1.5.1 zip actually carried.
write_profile() {
  local path="$1"; shift
  python3 - "$path" "$@" <<'PY'
import plistlib, sys
path, groups = sys.argv[1], sys.argv[2:]
plistlib.dump({"Entitlements": {"com.apple.security.application-groups": list(groups)}},
              open(path, "wb"))
PY
}

expect() {  # expect <want-rc> <label> <ents> [profile] 
  local want="$1" label="$2" ents="$3" profile="${4:-}"
  local out rc
  if [ -n "$profile" ]; then
    out=$(python3 "$PY" --label "$label" --entitlements "$ents" --profile "$profile" \
            --team "$TEAM_DEMO" 2>&1)
  else
    out=$(python3 "$PY" --label "$label" --entitlements "$ents" --team "$TEAM_DEMO" 2>&1)
  fi
  rc=$?
  if [ "$rc" -eq "$want" ]; then
    ok "rc=$rc — $label: $(printf '%s' "$out" | head -1)"
  else
    bad "$label: expected rc=$want, got rc=$rc — $out"
  fi
}

echo "app-group coverage — the 1.5.1 shape must be REFUSED, the 1.5.2 shape accepted"

# 1. THE SHIPPED DEFECT, reproduced as a fixture: an iOS-style group, a
#    profile with no application-groups entry. Must FAIL.
write_ents "$TMP/defect.ents.plist" "group.com.hscc.ios"
write_profile "$TMP/teamdirect.profile.plist"
expect 1 "defect-shape target (iOS-style group, Team Direct profile, no entries)" \
       "$TMP/defect.ents.plist" "$TMP/teamdirect.profile.plist"

# 2. THE FIX: team-prefixed group, same profile. Must PASS.
write_ents "$TMP/fixed.ents.plist" "$TEAM_DEMO.com.hscc.mac"
expect 0 "fixed-shape target (team-prefixed group, same profile)" \
       "$TMP/fixed.ents.plist" "$TMP/teamdirect.profile.plist"

# 3. The iOS path still works: the profile lists the group verbatim.
write_ents "$TMP/ios.ents.plist" "group.com.hscc.ios"
write_profile "$TMP/ios.profile.plist" "group.com.hscc.ios"
expect 0 "iOS-shape target (profile authorizes the group verbatim)" \
       "$TMP/ios.ents.plist" "$TMP/ios.profile.plist"

# 4. A profile that authorizes a DIFFERENT group is not coverage.
write_profile "$TMP/other.profile.plist" "group.com.somebody.else"
expect 1 "wrong-profile target (profile lists another group)" \
       "$TMP/ios.ents.plist" "$TMP/other.profile.plist"

# 5. A group that merely CONTAINS the team id is not the prefix.
write_ents "$TMP/embedded.ents.plist" "group.com.hscc.$TEAM_DEMO"
expect 1 "lookalike target (team id not at the front)" \
       "$TMP/embedded.ents.plist" "$TMP/teamdirect.profile.plist"

# 6. No team supplied: the checker must not wave a team-prefixed group through.
write_ents "$TMP/noteam.ents.plist" "$TEAM_DEMO.com.hscc.mac"
out=$(python3 "$PY" --label no-team-target --entitlements "$TMP/noteam.ents.plist" 2>&1)
if [ $? -eq 1 ] && printf '%s' "$out" | grep -q "no team id given"; then
  ok "rc=1 — no-team target refused rather than assumed covered"
else
  bad "no-team target: expected rc=1 + 'no team id given', got: $out"
fi

# 7. A target entitled to NOTHING cannot reach a shared container either.
write_ents "$TMP/empty.ents.plist"
expect 1 "unentitled target (no application-groups entitlement)" \
       "$TMP/empty.ents.plist" "$TMP/teamdirect.profile.plist"

# 8. The rule itself is exercised, not just the CLI: a mixed list where ONE
#    group is uncovered still fails, and says which.
write_ents "$TMP/mixed.ents.plist" "$TEAM_DEMO.com.hscc.mac" "group.com.hscc.ios"
out=$(python3 "$PY" --label mixed-target --entitlements "$TMP/mixed.ents.plist" \
        --profile "$TMP/teamdirect.profile.plist" --team "$TEAM_DEMO" 2>&1)
if [ $? -eq 1 ] \
   && printf '%s' "$out" | grep -q "'group.com.hscc.ios'" \
   && ! printf '%s' "$out" | grep -q "FAIL.*$TEAM_DEMO.com.hscc.mac"; then
  ok "rc=1 — mixed target: names the uncovered group, does not fault the covered one"
else
  bad "mixed target: expected exactly one named offender, got: $out"
fi

echo ""
if [ "$rc" -eq 0 ]; then
  echo "APP GROUP COVERED CHECK PASSED — an ungranted App Group cannot reach a release"
else
  echo "APP GROUP COVERED CHECK FAILED — see above" >&2
fi
exit "$rc"

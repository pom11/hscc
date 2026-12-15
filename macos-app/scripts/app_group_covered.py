#!/usr/bin/env python3
"""app_group_covered.py — does a built target's App Group actually EXIST?

t_b53d1281. apps 1.5.1 shipped both macOS targets entitled to the iOS-style
`group.com.hscc.ios` while the embedded Mac Team Direct provisioning profiles
authorized no application-groups at all. Entitlements are a REQUEST; a
container only exists when something GRANTS it. The extension then read nil
and every desktop widget showed "Set up in HSCC", while the menu-bar app —
which is allowed to fall back to its own defaults — reported a healthy
cluster. Nothing in the build or the signature complained.

Two ways a group is granted, and only two:

  1. the embedded profile lists it under
     Entitlements → com.apple.security.application-groups (the iOS path), or
  2. it is TEAM-PREFIXED — `<TeamID>.<something>` — the macOS sandbox form
     that the team membership itself grants, with no profile entry.

Anything else is a container that will not exist on the operator's Mac, and
this exits 1 on it. The iOS-style name on a target whose profile does not
list it is the exact 1.5.1 shape, so it is named in the message.

Usage (one target):
  python3 app_group_covered.py --label HSCCMac \
      --entitlements <plist> --profile <plist> --team <TEAMID>

`--profile` may be omitted (or point at a missing file) for a target that
ships without one; the team-prefix rule still applies. Both inputs are
plain plists — the caller decodes a signed .provisionprofile with
`security cms -D` and dumps entitlements with `codesign -d --entitlements -o`.
"""

import argparse
import plistlib
import sys

APP_GROUPS = "com.apple.security.application-groups"


def read_plist(path):
    with open(path, "rb") as handle:
        return plistlib.load(handle)


def profile_groups(path):
    """The application-groups the profile authorizes (may legitimately be none)."""
    if not path:
        return []
    body = read_plist(path)
    entitlements = body.get("Entitlements") or {}
    return list(entitlements.get(APP_GROUPS) or [])


def entitled_groups(path):
    body = read_plist(path)
    return list(body.get(APP_GROUPS) or [])


def check(label, entitled, authorized, team):
    """Return a list of human-readable problems; empty means every group is granted."""
    problems = []
    if not entitled:
        problems.append(
            f"{label}: no {APP_GROUPS} entitlement at all — "
            "the target cannot open any shared container")
    if not team:
        problems.append(
            f"{label}: no team id given, so a team-prefixed group cannot be "
            "recognized. Pass --team (release.sh has it from HSCC_DEVELOPMENT_TEAM).")
    for group in entitled:
        if group in authorized:
            continue
        if team and group.startswith(team + "."):
            continue
        problems.append(
            f"{label}: entitled to '{group}', which NOTHING grants — it is in "
            f"neither the embedded profile's {APP_GROUPS} "
            f"({', '.join(authorized) if authorized else 'no entries'}) "
            f"nor the team-prefixed form '{team}.…'. On macOS an iOS-style "
            "'group.' name needs a profile entry or the container is denied: "
            "this is the apps 1.5.1 defect, and it must never ship again.")
    return problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--entitlements", required=True)
    ap.add_argument("--profile")
    ap.add_argument("--team", default="")
    args = ap.parse_args()

    try:
        entitled = entitled_groups(args.entitlements)
        authorized = profile_groups(args.profile)
    except (OSError, ValueError) as exc:
        print(f"FAIL {args.label}: cannot read inputs: {exc}", file=sys.stderr)
        return 2

    problems = check(args.label, entitled, authorized, args.team)
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if not problems:
        print(f"ok {args.label}: {', '.join(entitled)} "
              f"({'profile-authorized' if any(g in authorized for g in entitled) else 'team-prefixed'})")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

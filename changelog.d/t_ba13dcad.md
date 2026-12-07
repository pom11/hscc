kind: Fixed
task: t_ba13dcad

Picking a theme now applies it immediately, in the app that picked it. The
Appearance picker's write goes through `AppThemeState.select` — the one route
that persists the choice to the App Group AND publishes it to the app root —
so a tap re-themes every themed surface and flips the window's colour scheme
without a relaunch or a foreground entry. The injected `setAppTheme`
environment setter is gone: persisting and applying were two calls a caller
had to pair, and the pair was the HOLD. `scripts/theme_write_publishes_check.sh`
gates it by compiling the real `Theme.swift` and running the write, asserting
the published value and the stored key move from that single call, that no
foreign write publishes on its own (no polling, no notifications), and that the
foreground re-read stays the only other path into the mechanism.

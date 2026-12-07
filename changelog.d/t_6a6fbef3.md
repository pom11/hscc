kind: Changed

- **`ios-app` — the macOS Appearance pane refuses to offer the theme picker
  when the build cannot name its App Group.** `AppGroup.suiteName` falls back
  to a group derived from the calling target's own bundle id when the
  `HSCCAppGroup` Info.plist key is missing or unexpanded; app and widget
  extension have different bundle ids, so such a build's settings writes land
  in a group the readers never name, silently. The plist-key decision now
  lives once as `AppGroup.configuredSuiteName` (same rule, same `suiteName`
  behaviour), and the macOS theme pane renders an error row instead of
  `AppThemeRows` when it is nil. The five-row picker itself already ships:
  the macOS Settings window embeds the shared `WidgetAppearanceView` whose
  App Theme detail draws it (B1, #859).

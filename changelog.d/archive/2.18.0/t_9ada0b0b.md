kind: Added
task: t_9ada0b0b

- **Five themes exist as design tokens, and one key will store the choice.**
  `AppTheme` (ember / graphite / midnight / phosphor / paper) is the stored
  answer to "which theme": Foundation-only, so a widget, a Live Activity or
  the macOS target can name one without importing any UI, persisted as the
  rawValue string under the new `AppGroup.themeKey` (`hscc.theme`). Its
  default is `ember` — today's shipped look — so a device that never opens a
  picker does not change appearance. `Theme.tokens(for:)` is what each theme
  MEANS: desk / bg / bg2 / line / tx / tx2 / tx3 / acc / ok / warn / bad /
  info, plus a radius and a font design. The switch is exhaustive over
  `AppTheme`, so a theme added without tokens is a build error rather than a
  surface quietly drawing the wrong palette; `desk` is a `Backdrop` (stops +
  kind) rather than one `Color` because two of the five backgrounds are
  gradients, and averaging them to a flat fill drops the depth that is most
  of those two themes. `isLight` is the single owner of "Paper is light, the
  other four are dark", so a themed scene cannot forget it. Token fields keep
  the design reference's own names (`--bg2` to `bg2`) rather than inventing a
  second vocabulary, so a themed surface and the reference diff line for
  line and both platforms share one name per token. Nothing reads any of it
  yet — the picker and each themed surface is its own card, so no screen
  changes in this release.
---
kind: Verified
order: 1

- `ios-app/scripts/build_check.sh`: every iOS target compiles clean, 0 errors
  and 0 warnings (quote the run for its per-target file counts — this entry
  deliberately does not transcribe them). The two files this touches are the
  ones both macOS targets already compile by path, so that one run covers
  both platforms' source sets without a device or a simulator.
- `ios-app/scripts/check_theme.sh` prints byte-identical output with and
  without this diff: every new colour literal is confined to
  `Sources/HSCC/Views/Theme.swift`, the one file that gate exempts, and the
  only new door to a raw value is a `private rgba()` declared next to the
  existing `hex()`, in the same file. The findings it still reports are
  pre-existing on `main` in `NativeStyleKit.swift` — none of them are in
  this diff, and routing that file's colours through these tokens is its own
  card.

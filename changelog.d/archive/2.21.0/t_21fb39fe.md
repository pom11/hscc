kind: Changed
task: t_21fb39fe

- ios(widgets): the MergeQueue families (re-style 5/5, chain finale) now
  speak the chain's structural language. All three head panes and the
  four Home Screen state panes replace their hand-drawn `Text("Merge
  queue")` labels with the shared `NativeHeader` (H mark + uppercase
  caption, NativeStyleKit), and the project name moves into the header's
  right slot. At systemSmall the right slot is dropped entirely — chip +
  caption + project pixel-proven to ellipsize BOTH strings at 158pt — so
  the caption stays whole and the project identity rides the Medium and
  Large headers. Ink follows the theme, not the system scheme: the
  PipelineTrack waiting-stage fill left its `Color.secondary` VALUE for
  the theme-resolved `secondaryText` at 0.2 (the #989 decision surfaced
  during the rebase), and the caption and Large-row stage-label
  ternaries that coerced both branches to `Color` values became explicit
  per-branch shape styles. The Medium footer carries its `AsOfStamp`
  again as the last line — the header move had silently orphaned it. The
  accessory families were checked and left byte-consistent with the
  shipped CardsRunning idiom.

kind: Fixed

- **Every popover surface now resolves the SELECTED theme — Paper no longer
  renders a dark dropdown on a light backdrop.** The dropdown's surfaces
  were already token-driven, but the theme those tokens resolved against
  came from one live read (`AppThemeSelection.current()`), which no render
  harness — and no future non-app caller — can supply: the selection lives
  in a shared App-Group key a swiftc-CLI process neither owns nor may
  write. The effect was the reviewer's 00:4x render: the gear's actions
  panel (and every body surface around it) drew the DEFAULT theme's
  backdrop in all five theme frames, dark ink on Paper's light desk. The
  view now carries a 4th harness seam, `themeOverride` — nil in the app,
  the loop's theme in the render — and `render_harness` refuses the old
  defect by pixels: the panel's padding band must sample the frame theme's
  own `bg2` (3/255, opaque themes), and all five frames' band samples must
  be five different byte triples, a pass that could not exist before the
  seam because every sample was the default theme's byte for byte.

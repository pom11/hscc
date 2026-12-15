kind: Fixed
task: t_fd6323de

- **`ios-app/scripts/render_harness.sh` — the batch render harness draws
  BOTH platform arms now, and an unshipped (kind, size) slot is a visible
  n/a, never a frame.** Before this the gate rendered only the ios arm:
  the macos geometry (170 / 364x170 / 364x382 / 768x382) was never drawn,
  and the single-family kinds answered the unaskable sizes with clipped
  defensive bodies that counted as passes — the XL-only orchpad dashboard
  drew a clipped XL body at all three ios sizes while its only REAL
  frame, the 768x382 macos xl, sat undrawn. `renderWidgets` now decides
  support per (kind, slug) at runtime from the registry manifests
  (`widgets/*.json` coverage arrays — the same cells that generate
  WIDGET_COVERAGE.md): only a declared-and-renders cell draws, every
  other cell prints `n/a: <kind>-<slug> — <cell> — no frame drawn`, and
  an unreadable or short manifest fails the batch before any PNG.
  `widgetVariants` names each kind's manifest id and keeps only shipped
  arms.

---
kind: Fixed
task: t_fd6323de

- **`ios-app/widgets/orchpad_dashboard.json` — the macOS systemExtraLarge
  cell said `absent`; it is a shipped layout.**
  `OrchpadDashboardWidget.swift` declares
  `.supportedFamilies([.systemExtraLarge])` and its dispatch names
  `XLDashboard` for that case, so by the audit's own definition the cell
  is declared-and-renders — the mislabeled cell is exactly why a
  manifest-gated harness would skip the dashboard's one real frame.
  Generated coverage table regenerated.

---
kind: Fixed
task: t_fd6323de

- **`macos-app/scripts/render_harness.sh` — the macOS twin's swiftc
  source union was stale (red on main, 90 errors).** Sixteen ios-tree
  sources (Node / Throughput / Temperatures / Orchpad
  NextDue-NextUp-Health-Board-Dashboard) had been added to the ios arm
  only as the widgets landed; the shared harness body referenced their
  types, so the twin — the second entry point to that body — could not
  compile at all. Added in ios-arm order.

---
kind: Verified
task: t_fd6323de

- **Both arms exercised in one harness run, and the dashboard frame is
  real.** One run of `ios-app/scripts/render_harness.sh`:
  `support: 28 of 48 ios kind x size slots ship a layout (20 n/a)` +
  `140 written, 0 failed`, then `support: 32 of 64 macos ... (32 n/a)` +
  `160 written, 0 failed`; 52 n/a lines total, each quoting its registry
  cell. `macos/<theme>/orchpad-dashboard-xl.png` = 1536x764 device px
  (the 768x382 frame at scale 2), vision-checked: complete
  header/three-column/footer, nothing clipped. Non-vacuity: a widgets
  dir with one manifest removed fails both arms naming the two
  board-kind consumers, writing ZERO PNGs. The macOS twin passes end to
  end (`widgets: 160 written, 0 failed` + `popover: 5 written, 0
  failed`).

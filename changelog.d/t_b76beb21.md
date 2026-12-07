kind: Fixed
task: t_b76beb21

- **`ios-app/Sources/HSCCWidgets/ClusterWidgetViews.swift` — cluster-l's 2 h trend line is drawn from the first plotted point.** The open stroke path started with `addLine` and no current point, so the first segment was dropped and the line appeared missing over the first ~20 % of the chart while the area already rose from x = 0; both paths now move to their first point explicitly.

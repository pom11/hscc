import Foundation

// render_harness (macOS tree) — argv: <fixtures-dir> <out-dir> <widgets-dir>.
// Widgets first (the shared renderWidgets body, macos geometry), then the
// menu-bar popover leg from popover.swift. One process, both legs; either
// failing prints a FAILED banner and exits non-zero.

let args = CommandLine.arguments
guard args.count == 4 else {
    print("usage: render_harness <fixtures-dir> <out-dir> <widgets-dir>")
    exit(2)
}
let status: Int32 = MainActor.assumeIsolated {
    // ONE pin, read once, for both legs — a popover aged against a different
    // instant than the widgets beside it is the same defect wearing a hat.
    let now = harnessNow(fixturesDir: args[1])
    let widgets = renderWidgets(platform: "macos", fixturesDir: args[1],
                                widgetsDir: args[3], outRoot: args[2], now: now)
    let popover = renderPopover(fixturesDir: args[1], outRoot: args[2], now: now)
    return (widgets == 0 && popover == 0) ? 0 : 1
}
print(status == 0 ? "RENDER HARNESS PASSED (macos)" : "RENDER HARNESS FAILED (macos)")
exit(status)

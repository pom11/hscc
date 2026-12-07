import Foundation

// render_harness (macOS tree) — argv: <fixtures-dir> <out-dir>.
// Widgets first (the shared renderWidgets body, macos geometry), then the
// menu-bar popover leg from popover.swift. One process, both legs; either
// failing prints a FAILED banner and exits non-zero.

let args = CommandLine.arguments
guard args.count == 3 else {
    print("usage: render_harness <fixtures-dir> <out-dir>")
    exit(2)
}
let status: Int32 = MainActor.assumeIsolated {
    let widgets = renderWidgets(platform: "macos", fixturesDir: args[1], outRoot: args[2])
    let popover = renderPopover(fixturesDir: args[1], outRoot: args[2])
    return (widgets == 0 && popover == 0) ? 0 : 1
}
print(status == 0 ? "RENDER HARNESS PASSED" : "RENDER HARNESS FAILED")
exit(status)

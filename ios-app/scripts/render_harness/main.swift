import Foundation

// render_harness (iOS tree) — argv: <platform> <fixtures-dir> <out-root>.
// The batch widget render; the popover leg lives in the macOS tree's main.

let args = CommandLine.arguments
guard args.count == 4 else {
    print("usage: render_harness <macos|ios> <fixtures-dir> <out-dir>")
    exit(2)
}
let status = MainActor.assumeIsolated {
    renderWidgets(platform: args[1], fixturesDir: args[2], outRoot: args[3])
}
if status == 0 {
    print("RENDER HARNESS PASSED")
} else {
    print("RENDER HARNESS FAILED")
}
exit(status)

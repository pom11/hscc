import Foundation

// render_harness (iOS tree) — argv: <platform> <fixtures-dir> <out-root>
// <widgets-dir>. The batch widget render; the popover leg lives in the
// macOS tree's main. The script runs this once per platform, so one
// process renders one geometry.

let args = CommandLine.arguments
guard args.count == 5 else {
    print("usage: render_harness <macos|ios> <fixtures-dir> <out-dir> <widgets-dir>")
    exit(2)
}
let status = MainActor.assumeIsolated {
    // One pin for the process, read off the fixtures before anything renders.
    let now = harnessNow(fixturesDir: args[2])
    return renderWidgets(platform: args[1], fixturesDir: args[2],
                         widgetsDir: args[4], outRoot: args[3], now: now)
}
if status == 0 {
    print("RENDER HARNESS PASSED (\(args[1]))")
} else {
    print("RENDER HARNESS FAILED (\(args[1]))")
}
exit(status)

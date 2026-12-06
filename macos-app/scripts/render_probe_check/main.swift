import AppKit
import Foundation
import SwiftUI

// ===========================================================================
// macos-app render probe — the two unknowns that stand between the widgets
// pipeline (A3) and the desktop app.
//
// 1. THE DESKTOP WIDGET SURFACE IS THE iOS SOURCE. `macos-app/project.yml`
//    gives `HSCCMacWidgets` the source path `../ios-app/Sources/HSCCWidgets`,
//    so the desktop extension has no views of its own to render: the question
//    is only whether they assemble and rasterise from THIS root, with THIS
//    target's file list. That is leg "shared".
//
// 2. THE DESKTOP APP'S OWN VIEWS DRAW ASSET-CATALOG IMAGES. `MenuBarLabel`
//    draws `Image("MenuBarIcon")`, and `DashboardFleetSection` is an extension
//    of `DashboardView`, which owns a live `DashboardMonitor`. A swiftc-built
//    CLI has no asset catalog and no bundle, so leg "asset" measures the
//    renderer's reach directly: `NSImage(named:)` for the catalog name, and
//    the same frame drawn with a system symbol, which needs no catalog.
//
// Nothing here transcribes a widget's data: the shared leg drives the real
// `MonitorResponse` -> `FleetProjection` -> `ClusterEntry` chain off the iOS
// gate's committed fixture, themed by the iOS gate's committed theme fixture,
// so both apps measure the same pixels from the same two files.
//
// Usage: render_probe_check <monitor-fixture> <theme-fixture> <out-dir>
// ===========================================================================

var checks = 0
var failures: [String] = []
var writtenPNGs: [(path: String, bytes: Int)] = []

func expect(_ group: String, _ name: String, _ ok: Bool) {
    checks += 1
    if ok {
        print("  ok: \(group) — \(name)")
    } else {
        failures.append("\(group): \(name)")
        print("FAIL: \(group) — \(name)")
    }
}

func expectEquals<T: Equatable>(_ group: String, _ name: String, _ want: T, _ got: T) {
    expect(group, name + " (got \(got))", want == got)
}

func readData(_ path: String, _ what: String) -> Data {
    guard let data = FileManager.default.contents(atPath: path) else {
        print("FATAL: \(what) not readable at \(path)")
        exit(2)
    }
    return data
}

func channelDelta(_ a: (Double, Double, Double), _ b: (Double, Double, Double)) -> Double {
    max(abs(a.0 - b.0), max(abs(a.1 - b.1), abs(a.2 - b.2)))
}

/// 8-bit slack. The iOS probe measured the renderer byte-exact, so anything
/// wider than quantisation is a real difference, not noise.
let pixelTolerance = 2.0 / 255.0

struct Raster {
    let path: String
    let bytes: Int
    let bitmap: NSBitmapImageRep

    /// UNTRANSFORMED components. The iOS probe measured that
    /// `Color(red:g:b:)` lands verbatim in the calibrated-space PNG
    /// `ImageRenderer` writes, and that a `.sRGB` conversion on read moves
    /// every channel by 0.04-0.09 — a byte-exact render read as a failure.
    func pixel(_ x: Int, _ y: Int) -> (Double, Double, Double)? {
        guard let c = bitmap.colorAt(x: x, y: y) else { return nil }
        return (Double(c.redComponent), Double(c.greenComponent), Double(c.blueComponent))
    }

    func isNonUniform(step: Int = 4) -> Bool {
        var lows = [Double](repeating: 1, count: 3)
        var highs = [Double](repeating: 0, count: 3)
        var samples = 0
        var y = 0
        while y < high {
            var x = 0
            while x < wide {
                if let p = pixel(x, y) {
                    lows[0] = min(lows[0], p.0); highs[0] = max(highs[0], p.0)
                    lows[1] = min(lows[1], p.1); highs[1] = max(highs[1], p.1)
                    lows[2] = min(lows[2], p.2); highs[2] = max(highs[2], p.2)
                    samples += 1
                }
                x += step
            }
            y += step
        }
        guard samples > 0 else { return false }
        return ((0..<3).map { highs[$0] - lows[$0] }.max() ?? 0) > 0.05
    }

    var wide: Int { bitmap.pixelsWide }
    var high: Int { bitmap.pixelsHigh }
}

@MainActor
func renderPNG<V: View>(_ name: String, _ view: V,
                        size: CGSize, scale: CGFloat, outDir: String) -> Raster? {
    let renderer = ImageRenderer(content: view.frame(width: size.width, height: size.height))
    renderer.scale = scale
    renderer.proposedSize = ProposedViewSize(width: size.width, height: size.height)
    guard let image = renderer.nsImage else { return nil }
    guard let tiff = image.tiffRepresentation, let source = NSBitmapImageRep(data: tiff) else {
        return nil
    }
    guard let png = source.representation(using: .png, properties: [:]) else { return nil }
    let path = "\(outDir)/\(name).png"
    do {
        try png.write(to: URL(fileURLWithPath: path))
    } catch {
        print("FATAL: \(path) could not be written: \(error)")
        exit(2)
    }
    guard let reread = NSBitmapImageRep(data: readData(path, "rendered PNG")) else {
        print("FATAL: \(path) did not decode back into a bitmap")
        exit(2)
    }
    writtenPNGs.append((path, png.count))
    print("  png: \(path) \(png.count) bytes \(reread.pixelsWide)x\(reread.pixelsHigh)")
    return Raster(path: path, bytes: png.count, bitmap: reread)
}

@MainActor
func run(monitorFixture: String, themeFixture: String, outDir: String) -> Int32 {
    // --- control: can this host raster at all? -----------------------------
    let want = (0.2, 0.6, 0.9)
    guard let control = renderPNG("mac-control-rect",
                                  Rectangle().fill(Color(red: want.0, green: want.1, blue: want.2)),
                                  size: CGSize(width: 40, height: 30), scale: 2,
                                  outDir: outDir) else {
        print("MAC RENDER PROBE DEFERRED — 0 PNGs: ImageRenderer returned no image for a flat "
              + "rectangle, so this host has no raster session. Nothing about the desktop "
              + "sources was judged.")
        return 0
    }
    expectEquals("control", "control render is the requested pixel size",
                 "80x60", "\(control.wide)x\(control.high)")
    if let centre = control.pixel(40, 30) {
        expect("control", "control render's centre pixel is the colour requested",
               channelDelta(centre, want) <= pixelTolerance)
    } else {
        expect("control", "control render answers pixel reads", false)
    }

    // --- shared: the desktop extension's own sources, from this root -------
    guard let response = try? JSONDecoder().decode(MonitorResponse.self,
                                                   from: readData(monitorFixture, "monitor fixture")),
          let fleet = FleetProjection(projecting: response) else {
        print("FATAL: the committed monitor fixture did not decode + project")
        return 2
    }
    let themed: WidgetStyle
    do {
        themed = try JSONDecoder().decode(WidgetStyle.self,
                                         from: readData(themeFixture, "theme fixture"))
    } catch {
        print("FATAL: the theme fixture did not decode: \(error)")
        return 2
    }
    expectEquals("shared", "the desktop build projects the fixture's 4 hosts", 4,
                 fleet.tally.nodesTotal)
    expectEquals("shared", "the theme fixture reached this root intact",
                 "#1E3A8AFF", themed.background.hex)
    let entry = ClusterEntry(date: Date(timeIntervalSince1970: 1_788_468_629),
                             fleet: fleet, configured: true, paused: false)
    let small = CGSize(width: 156, height: 136)
    let themeRGB = (themed.background.red, themed.background.green, themed.background.blue)
    guard let tile = renderPNG("mac-cluster-small-themed",
                               SmallClusterWidget(entry: entry)
                                   .widgetStyle(themed)
                                   .widgetSurfaceChrome(themed),
                               size: small, scale: 2, outDir: outDir) else {
        expect("shared", "the desktop widget body rendered from this root", false)
        return finish()
    }
    expectEquals("shared", "the desktop render is the requested pixel size",
                 "312x272", "\(tile.wide)x\(tile.high)")
    expect("shared", "the desktop render is not an empty frame", tile.isNonUniform())
    var sampled = 0, onTheme = 0
    for point in [(tile.wide / 2, 2), (tile.wide / 2, tile.high - 3),
                  (2, tile.high / 2), (tile.wide - 3, tile.high / 2)] {
        guard let p = tile.pixel(point.0, point.1) else { continue }
        sampled += 1
        if channelDelta(p, themeRGB) <= pixelTolerance { onTheme += 1 }
    }
    expectEquals("shared", "every desktop background sample was readable", 4, sampled)
    expectEquals("shared", "every desktop background sample is the themed colour", 4, onTheme)

    // --- asset: how far the renderer reaches into the desktop APP views ----
    // `MenuBarLabel` draws `Image("MenuBarIcon")`, a catalog asset. A CLI has
    // no catalog, so this leg measures the reach rather than asserting a
    // guess, and names what a real desktop-app render would need.
    let assetGroup = "asset"
    let catalog = NSImage(named: "MenuBarIcon")
    print("  measure: NSImage(named: \"MenuBarIcon\") -> \(catalog == nil ? "nil" : "an image")")
    print("  measure: Bundle.main.resourcePath -> \(Bundle.main.resourcePath ?? "nil")")
    expect(assetGroup, "no asset catalog resolves for a swiftc-built CLI", catalog == nil)
    // The same shape drawn from a system symbol needs no catalog, and proves
    // the nil above is the catalog and not the symbol renderer.
    guard let symbol = renderPNG("mac-symbol-glyph",
                                 Image(systemName: "square.grid.2x2")
                                     .font(.system(size: 40))
                                     .foregroundStyle(Color(red: 0.2, green: 0.6, blue: 0.9)),
                                 size: CGSize(width: 48, height: 48), scale: 2,
                                 outDir: outDir) else {
        expect(assetGroup, "a system symbol rendered without a catalog", false)
        return finish()
    }
    expect(assetGroup, "the system symbol frame is not blank", symbol.isNonUniform(step: 2))
    expect(assetGroup, "a system symbol still rasterises at the requested size",
           symbol.wide == 96 && symbol.high == 96)
    return finish()
}

func finish() -> Int32 {
    let total = writtenPNGs.reduce(0) { $0 + $1.bytes }
    if failures.isEmpty {
        print("MAC RENDER PROBE PASSED — \(writtenPNGs.count) PNGs, \(total) bytes, "
              + "\(checks) assertions, desktop widget sources + asset reach measured")
        return 0
    }
    print("MAC RENDER PROBE FAILED — \(failures.count) of \(checks) assertions, "
          + "\(writtenPNGs.count) PNGs written")
    for f in failures { print("  - \(f)") }
    return 1
}

let args = CommandLine.arguments
guard args.count == 4 else {
    print("usage: render_probe_check <monitor-fixture> <theme-fixture> <out-dir>")
    exit(2)
}
try? FileManager.default.createDirectory(atPath: args[3],
                                         withIntermediateDirectories: true,
                                         attributes: nil)
let status = MainActor.assumeIsolated {
    run(monitorFixture: args[1], themeFixture: args[2], outDir: args[3])
}
exit(status)

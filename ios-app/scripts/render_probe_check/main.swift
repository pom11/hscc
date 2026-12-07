import AppKit
import Foundation
import SwiftUI

// ===========================================================================
// render_probe_check — does SwiftUI's ImageRenderer actually write a themed
// PNG of a REAL widget view, from a swiftc-built command-line binary?
//
// Nothing in this repo has ever drawn a pixel in a gate: every other
// `*_check.sh` compiles the widget views and asserts their DATA, and
// `build_check.sh` only compiles them. The widgets+themes render pipeline
// (A3) needs to know whether an off-screen renderer is even available to a
// headless CLI before it is designed, so this probe answers that with pixels
// rather than opinion:
//
//   * one real, shipped widget body (`SmallClusterWidget`, the cluster C1
//     small tile) — not a toy view;
//   * driven by the committed scrubbed `/v1/cluster/monitor` fixture through
//     the real projection (no fixture transcription anywhere here);
//   * themed by a `WidgetStyle` decoded from a committed fixture and handed to
//     the view through the app's OWN `widgetSurfaceChrome` modifier, which is
//     what `WidgetStylePreview` uses in Settings;
//   * at an explicit point size and scale, asserted against the decoded PNG's
//     own pixel dimensions.
//
// A PASS is only printed when PNGs exist and their bytes were measured; the
// count and the byte totals are printed so a green can be read, not trusted.
// When the host cannot raster at all (no window-server session — a GitHub
// runner is the case that matters), the CONTROL render fails first, the run
// prints DEFERRED with 0 PNGs, and it never prints a PASSED banner.
//
// Usage: render_probe_check <monitor-fixture> <theme-fixture> <out-dir>
//
// The out dir is scratch and is never a repo path; the caller owns it.
// ===========================================================================

var checks = 0
var failures: [String] = []
var writtenPNGs: [(path: String, bytes: Int, wide: Int, high: Int)] = []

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

/// The largest per-channel distance between two sampled colours, 0...1.
func channelDelta(_ a: (Double, Double, Double), _ b: (Double, Double, Double)) -> Double {
    max(abs(a.0 - b.0), max(abs(a.1 - b.1), abs(a.2 - b.2)))
}

/// One 8-bit step, doubled. The renderer is measured byte-exact against the
/// colour the app asked for, so the only legitimate slack is quantisation.
let pixelTolerance = 2.0 / 255.0

// ---------------------------------------------------------------------------
// Rendering. `ImageRenderer` is `@MainActor`-isolated and so is everything
// AppKit-facing here, which is why `run` is `@MainActor` and the only call
// site is the `assumeIsolated` at the bottom of the file.
// ---------------------------------------------------------------------------

struct Raster {
    let path: String
    let bytes: Int
    let bitmap: NSBitmapImageRep

    var wide: Int { bitmap.pixelsWide }
    var high: Int { bitmap.pixelsHigh }

    /// The calibrated components of one pixel, UNTRANSFORMED, or nil when the
    /// decoded bitmap refuses to answer — a nil here is a located harness
    /// failure, never a silent pass.
    ///
    /// Measured, not assumed (t_2d836e37): the PNG `ImageRenderer` writes
    /// decodes back as `NSCalibratedRGBColorSpace`, and `Color(red:g:b:)` — the
    /// only shape `Theme` and `WidgetColor` ever build — lands in it VERBATIM:
    /// 0.2/0.6/0.9 came back as 0.2/0.6/229-255, and #1E3A8A as exactly
    /// 30-58-138 over 255. Asking the colour for `.sRGB` instead — the obvious
    /// thing to do — applies a gamma transform on top of that and moves every
    /// channel by 0.04-0.09, which is how a byte-exact render reads as a colour
    /// FAILURE. That is the trap here: the reader, not the renderer, was wrong.
    func pixel(_ x: Int, _ y: Int) -> (Double, Double, Double)? {
        guard let c = bitmap.colorAt(x: x, y: y) else { return nil }
        return (Double(c.redComponent), Double(c.greenComponent), Double(c.blueComponent))
    }

    /// Whether the frame carries more than one colour. A blank frame is the
    /// failure mode a "bytes > 0" assertion cannot see, so the probe measures
    /// the spread itself: max per-channel range across a coarse sample grid.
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
        let range = (0..<3).map { highs[$0] - lows[$0] }.max() ?? 0
        return range > 0.05
    }
}

/// Render `view` at a fixed point size and scale, write a PNG, and hand back
/// the decoded bitmap so the assertions read the FILE rather than the
/// in-memory image. nil means the renderer produced nothing at all.
@MainActor
func renderPNG<V: View>(_ name: String, _ view: V,
                        size: CGSize, scale: CGFloat, outDir: String) -> Raster? {
    let renderer = ImageRenderer(content: view.frame(width: size.width, height: size.height))
    renderer.scale = scale
    renderer.proposedSize = ProposedViewSize(width: size.width, height: size.height)
    guard let image = renderer.nsImage else { return nil }
    guard let tiff = image.tiffRepresentation, let source = NSBitmapImageRep(data: tiff) else {
        print("  render: \(name) produced an NSImage with no bitmap representation")
        return nil
    }
    guard let png = source.representation(using: .png, properties: [:]) else {
        print("  render: \(name) produced no PNG data")
        return nil
    }
    let path = "\(outDir)/\(name).png"
    do {
        try png.write(to: URL(fileURLWithPath: path))
    } catch {
        print("FATAL: \(path) could not be written: \(error)")
        exit(2)
    }
    // Read the bytes back off disk: the claim under test is about the FILE.
    guard let reread = NSBitmapImageRep(data: readData(path, "rendered PNG")) else {
        print("FATAL: \(path) did not decode back into a bitmap")
        exit(2)
    }
    let raster = Raster(path: path, bytes: png.count, bitmap: reread)
    writtenPNGs.append((path, raster.bytes, raster.wide, raster.high))
    print("  png: \(path) \(raster.bytes) bytes \(raster.wide)x\(raster.high)")
    return raster
}

// ---------------------------------------------------------------------------
// The themed widget surface, built exactly the way the Settings preview builds
// it: a fixed family frame with the app's own chrome modifier on the outside.
// ---------------------------------------------------------------------------

@MainActor
func clusterSmallSurface(_ entry: ClusterEntry, _ style: WidgetStyle,
                         size: CGSize) -> some View {
    SmallClusterWidget(entry: entry)
        .widgetStyle(style)
        .widgetSurfaceChrome(style)
}

// ---------------------------------------------------------------------------
// The legs
// ---------------------------------------------------------------------------

@MainActor
func run(monitorFixture: String, themeFixture: String, outDir: String) -> Int32 {
    let group = "control"
    // L0 — can this host raster AT ALL? A flat rectangle, no app code. This is
    // what separates "the app view failed" from "this machine has no display
    // server", and it is the only reason a DEFERRED can be trusted.
    let want = (0.2, 0.6, 0.9)
    guard let control = renderPNG("control-rect",
                                  Rectangle().fill(Color(red: want.0, green: want.1, blue: want.2)),
                                  size: CGSize(width: 40, height: 30), scale: 2,
                                  outDir: outDir) else {
        print("RENDER PROBE DEFERRED — 0 PNGs: the control rectangle produced no decodable "
              + "bitmap (`CGImageDestinationFinalize failed for output type public.tiff` is the "
              + "form it takes), so this host cannot raster at all. Render legs need a logged-in "
              + "mac; nothing about the widget sources was judged.")
        return 0
    }
    expect(group, "control render is the requested pixel size",
           control.wide == 80 && control.high == 60)
    if let centre = control.pixel(40, 30) {
        expect(group, "control render's centre pixel is the colour requested",
               channelDelta(centre, want) <= pixelTolerance)
    } else {
        expect(group, "control render answers pixel reads", false)
    }

    // L1 — the real projection off the committed fixture.
    let monitorGroup = "fixture"
    guard let response = try? JSONDecoder().decode(MonitorResponse.self,
                                                   from: readData(monitorFixture, "monitor fixture")),
          let fleet = FleetProjection(projecting: response) else {
        print("FATAL: the committed monitor fixture did not decode + project")
        return 2
    }
    expect(monitorGroup, "the fixture projects 4 hosts",
           fleet.tally.nodesTotal == 4 && fleet.tally.nodesUp == 4)
    let entry = ClusterEntry(date: Date(timeIntervalSince1970: 1_788_468_629),
                             fleet: fleet, configured: true, paused: false)
    expect(monitorGroup, "the entry carries the projected fleet",
           entry.fleet?.tally.nodesTotal == 4)

    // L2 — the theme fixture really decodes. `WidgetStyle.init(from:)` falls
    // back to the DEFAULTS for any key it cannot read, so a decode that
    // silently degraded would still render a PNG: every field the fixture
    // names is checked against the fixture, or a fallback would go unnoticed.
    let themeGroup = "theme"
    let themed: WidgetStyle
    do {
        themed = try JSONDecoder().decode(WidgetStyle.self,
                                         from: readData(themeFixture, "theme fixture"))
    } catch {
        print("FATAL: the theme fixture did not decode: \(error)")
        return 2
    }
    expectEquals(themeGroup, "the fixture's background survives decoding",
                 "#1E3A8AFF", themed.background.hex)
    expectEquals(themeGroup, "the fixture's primary text survives decoding",
                 "#F2F7FFFF", themed.primaryText.hex)
    expectEquals(themeGroup, "the fixture's font design survives decoding",
                 WidgetStyle.FontDesign.monospaced, themed.fontDesign)
    expectEquals(themeGroup, "the fixture's density survives decoding",
                 WidgetStyle.Density.compact, themed.density)
    // Compact density is a geometry claim, not only a colour one: the chrome's
    // padding and corner both move, so a density that fell back would render
    // the same colours at different geometry and every colour leg would pass.
    expectEquals(themeGroup, "compact density really moves the chrome padding",
                 CGFloat(8), themed.contentPadding)
    let themeBackground = (themed.background.red, themed.background.green, themed.background.blue)
    let defaultStyle = WidgetStyle()
    let defaultBackground = (defaultStyle.background.red,
                             defaultStyle.background.green,
                             defaultStyle.background.blue)
    // L5 below compares the two renders. It is only a measurement if the two
    // themes actually differ BEFORE anything is drawn.
    expect(themeGroup, "the themed background differs from the default one",
           channelDelta(themeBackground, defaultBackground) > 0.2)

    // L3 — the default theme, at the small family's size.
    let renderGroup = "render"
    let smallSize = CGSize(width: 156, height: 136)
    let plain = renderPNG("cluster-small-default",
                          clusterSmallSurface(entry, defaultStyle, size: smallSize),
                          size: smallSize, scale: 2, outDir: outDir)
    expect(renderGroup, "the default-theme render produced a PNG", plain != nil)

    // L4 — the same view, the same size, the fixture's theme.
    guard let themedRaster = renderPNG("cluster-small-themed",
                                       clusterSmallSurface(entry, themed, size: smallSize),
                                       size: smallSize, scale: 2, outDir: outDir) else {
        expect(renderGroup, "the themed render produced a PNG", false)
        return finish()
    }
    expectEquals(renderGroup, "the PNG is the requested point size at the requested scale",
                 "312x272", "\(themedRaster.wide)x\(themedRaster.high)")
    expect(renderGroup, "the themed PNG is not an empty frame", themedRaster.isNonUniform())

    // L5 — the theme reached the pixels. The chrome's own padding is 8 here,
    // so a sample near the top-centre edge is background, never a glyph.
    let probes = [(themedRaster.wide / 2, 2), (themedRaster.wide / 2, themedRaster.high - 3),
                  (2, themedRaster.high / 2), (themedRaster.wide - 3, themedRaster.high / 2)]
    var sampled = 0
    var onTheme = 0
    for (x, y) in probes {
        guard let p = themedRaster.pixel(x, y) else { continue }
        sampled += 1
        if channelDelta(p, themeBackground) <= pixelTolerance { onTheme += 1 }
    }
    expectEquals(renderGroup, "every background sample was readable", probes.count, sampled)
    expectEquals(renderGroup, "every background sample is the themed colour",
                 probes.count, onTheme)
    if let plainRaster = plain {
        var moved = 0
        for (x, y) in probes {
            guard let a = themedRaster.pixel(x, y), let b = plainRaster.pixel(x, y) else { continue }
            if channelDelta(a, b) > 0.1 { moved += 1 }
        }
        expectEquals(renderGroup, "the same points differ under the two themes",
                     probes.count, moved)
    }

    // L6 — a second size, so "at a given size" is a measured claim and not one
    // lucky frame. The medium family's width at a scale of 3.
    let mediumSize = CGSize(width: 295, height: 145)
    if let medium = renderPNG("cluster-medium-themed",
                              clusterSmallSurface(entry, themed, size: mediumSize),
                              size: mediumSize, scale: 3, outDir: outDir) {
        expectEquals(renderGroup, "the second size is its own pixel size",
                     "885x435", "\(medium.wide)x\(medium.high)")
        expect(renderGroup, "the bigger frame is not smaller in bytes",
               medium.bytes > themedRaster.bytes)
        expect(renderGroup, "the bigger frame is not empty", medium.isNonUniform())
    } else {
        expect(renderGroup, "the medium render produced a PNG", false)
    }

    return finish()
}

func finish() -> Int32 {
    let total = writtenPNGs.reduce(0) { $0 + $1.bytes }
    print("pngs: \(writtenPNGs.count), total \(total) bytes")
    if failures.isEmpty {
        print("RENDER PROBE PASSED — \(writtenPNGs.count) PNGs, \(total) bytes, "
              + "\(checks) assertions, one real widget body themed and drawn off-screen")
        return 0
    }
    print("RENDER PROBE FAILED — \(failures.count) of \(checks) assertions, "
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

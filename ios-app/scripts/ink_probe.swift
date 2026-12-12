// ink_probe.swift — WIDGET-THEME-INK proof measurement.
//
// Reads a PNG the render harness wrote and reports, per pixel-rect:
//   bg   = the modal (most frequent) colour of the whole frame — the card
//          background the row sits on;
//   ink  = the pixel in the rect with the largest |luminance - bg| ;
//   delta = that luminance distance (0...255 scale, simple channel mean —
//          the same yardstick the reviewer's 1/15/138 pre-fix numbers use).
//
// Colour-space rule from the render-probe skill: read the UNTRANSFORMED
// colorAt components (the PNG decodes as calibratedRGB, and Color(red:g:b:)
// lands in it verbatim — calling usingColorSpace(.sRGB) would re-gamma).
//
// Usage: ink_probe <png> [rect x y w h]   — no rect: whole-frame extremes.

import AppKit

let args = CommandLine.arguments
guard args.count >= 2,
      let data = try? Data(contentsOf: URL(fileURLWithPath: args[1])),
      let rep = NSBitmapImageRep(data: data) else {
    print("FATAL: cannot read \(args[1])")
    exit(2)
}
let W = rep.pixelsWide, H = rep.pixelsHigh

func lum(_ x: Int, _ y: Int) -> (Double, Double, Double, Double)? {
    guard let c = rep.colorAt(x: x, y: y) else { return nil }
    // Untransformed components — see header.
    let (r, g, b) = (c.redComponent, c.greenComponent, c.blueComponent)
    return ((r + g + b) / 3.0 * 255.0, r * 255.0, g * 255.0, b * 255.0)
}

// Modal colour over a coarse grid = the background.
var counts: [String: Int] = [:]
var best = "", bestN = 0
let step = 4
var y = 0
while y < H { var x = 0
    while x < W {
        if let L = lum(x, y) {
            let key = "\(Int(L.1.rounded()))_\(Int(L.2.rounded()))_\(Int(L.3.rounded()))"
            let n = (counts[key] ?? 0) + 1
            counts[key] = n
            if n > bestN { bestN = n; best = key }
        }
        x += step
    }
    y += step
}
guard best.contains("_"),
      let bgParts = tryParse(best) else {
    print("FATAL: no modal colour found"); exit(2)
}
func tryParse(_ s: String) -> [Double]? {
    let parts = s.split(separator: "_").compactMap { Double($0) }
    return parts.count == 3 ? parts : nil
}
let bgLum = (bgParts[0] + bgParts[1] + bgParts[2]) / 3.0

var x0 = 0, y0 = 0, x1 = W - 1, y1 = H - 1
if args.count == 6, let a = Int(args[2]), let b = Int(args[3]),
   let w = Int(args[4]), let h = Int(args[5]) {
    x0 = a; y0 = b; x1 = min(W - 1, a + w - 1); y1 = min(H - 1, b + h - 1)
}

var maxDelta = 0.0, inkAt = (0, 0), inkLum = 0.0, inkRGB = (0.0, 0.0, 0.0)
var yy = y0
while yy <= y1 { var xx = x0
    while xx <= x1 {
        if let L = lum(xx, yy) {
            let d = abs(L.0 - bgLum)
            if d > maxDelta { maxDelta = d; inkAt = (xx, yy); inkLum = L.0; inkRGB = (L.1, L.2, L.3) }
        }
        xx += 1
    }
    yy += 1
}
print("frame \(W)x\(H)")
print("bg   lum=\(String(format: "%.1f", bgLum)) rgb=\(best) coverage=\(String(format: "%.2f", Double(bestN) * Double(step * step) / Double(W * H)))")
print("rect x=\(x0) y=\(y0) w=\(x1 - x0 + 1) h=\(y1 - y0 + 1)")
print("ink  at=\(inkAt.0),\(inkAt.1) lum=\(String(format: "%.1f", inkLum)) rgb=(\(String(format: "%.0f", inkRGB.0)),\(String(format: "%.0f", inkRGB.1)),\(String(format: "%.0f", inkRGB.2)))")
print("delta \(String(format: "%.1f", maxDelta))")

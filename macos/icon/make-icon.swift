// Draws the 1024 px master of the application icon: `make-icon <output.png>`.
//
// The dark page of the web interface (`src/clern/web/static/css/app.css`) with its green
// and blue glows, a light "C", and one green cell, the square of the interface's logo and
// progress, set after the letter like a cursor. Two colours and an accent, readable at 32 px.
import CoreGraphics
import Foundation
import ImageIO

let output = URL(fileURLWithPath: CommandLine.arguments[1])

let ink = rgb(0xe6edf3)  // --fg, dark theme
let accent = rgb(0x3fb950)  // --ok, dark theme
let page = rgb(0x0d1117)  // --bg, dark theme
let pageTop = rgb(0x1c2128)  // --surface-2, dark theme
let glowGreen = rgb(0x27524b, 0.75)  // --glow-1, dark theme
let glowBlue = rgb(0x1f6feb, 0.18)  // --glow-2, dark theme
let edge = rgb(0xf0f6fc, 0.14)  // --border, dark theme

func rgb(_ hex: Int, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(
        srgbRed: CGFloat((hex >> 16) & 0xff) / 255, green: CGFloat((hex >> 8) & 0xff) / 255,
        blue: CGFloat(hex & 0xff) / 255, alpha: alpha)
}

/// A square with continuous corners, the shape macOS gives icons. Figma's corner smoothing
/// construction with radius `r` and smoothing `s`; Apple's shape is close to s = 0.6.
func squircle(_ rect: CGRect, radius r: CGFloat, smoothing s: CGFloat) -> CGPath {
    let degree = CGFloat.pi / 180
    let p = (1 + s) * r  // how far along each edge the corner begins
    let arcMeasure = 90 * (1 - s)
    let arcSection = sin(arcMeasure / 2 * degree) * r * sqrt(2)
    let alpha = (90 - arcMeasure) / 2
    let beta = 45 * s
    let c = r * tan(alpha / 2 * degree) * cos(beta * degree)
    let d = c * tan(beta * degree)
    let b = (p - arcSection - c - d) / 3
    let a = 2 * b
    let h = rect.width / 2
    let path = CGMutablePath()
    // The top right corner of a square centred on the origin (y up), turned four times:
    // a curve off the edge, an arc of the circle of radius r, a curve onto the next edge.
    for quarter in 0..<4 {
        let turn = CGAffineTransform(rotationAngle: -CGFloat(quarter) * .pi / 2)
            .concatenating(CGAffineTransform(translationX: rect.midX, y: rect.midY))
        func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x, y: y).applying(turn) }
        let start = point(h - p, h)
        if quarter == 0 { path.move(to: start) } else { path.addLine(to: start) }
        path.addCurve(
            to: point(h - p + a + b + c, h - d), control1: point(h - p + a, h),
            control2: point(h - p + a + b, h))
        let steps = 12
        for step in 1...steps {
            let angle = (90 - beta - (90 - 2 * beta) * CGFloat(step) / CGFloat(steps)) * degree
            path.addLine(to: point(h - r + r * cos(angle), h - r + r * sin(angle)))
        }
        path.addCurve(
            to: point(h, h - p), control1: point(h, h - d - arcSection - c),
            control2: point(h, h - d - arcSection - c - b))
    }
    path.closeSubpath()
    return path
}

func radialGlow(_ color: CGColor, at center: CGPoint, radius: CGFloat, in context: CGContext) {
    let colors = [color, color.copy(alpha: 0)!] as CFArray
    let gradient = CGGradient(colorsSpace: context.colorSpace, colors: colors, locations: [0, 1])!
    context.drawRadialGradient(
        gradient, startCenter: center, startRadius: 0, endCenter: center, endRadius: radius,
        options: [])
}

func drawIcon(in context: CGContext) {
    // The macOS grid: an 824 px shape in the 1024 px canvas, with a soft shadow below.
    let frame = CGRect(x: 100, y: 100, width: 824, height: 824)
    let shape = squircle(frame, radius: 185.4, smoothing: 0.6)
    context.saveGState()
    context.setShadow(offset: CGSize(width: 0, height: -10), blur: 22, color: rgb(0x000000, 0.32))
    context.addPath(shape)
    context.setFillColor(page)
    context.fillPath()
    context.restoreGState()

    context.saveGState()
    context.addPath(shape)
    context.clip()
    let colors = [pageTop, page] as CFArray
    let gradient = CGGradient(colorsSpace: context.colorSpace, colors: colors, locations: [0, 1])!
    context.drawLinearGradient(
        gradient, start: CGPoint(x: 0, y: frame.maxY), end: CGPoint(x: 0, y: frame.minY),
        options: [])
    radialGlow(glowGreen, at: CGPoint(x: frame.minX + 60, y: frame.maxY - 40), radius: 620, in: context)
    radialGlow(glowBlue, at: CGPoint(x: frame.maxX, y: frame.maxY), radius: 520, in: context)

    // The "C": a thick arc with round ends, open to the right.
    let center = CGPoint(x: 472, y: 512)
    let radius: CGFloat = 200
    let weight: CGFloat = 126
    let arc = CGMutablePath()
    arc.addArc(
        center: center, radius: radius, startAngle: 42 * .pi / 180, endAngle: 318 * .pi / 180,
        clockwise: false)
    context.addPath(
        arc.copy(strokingWithWidth: weight, lineCap: .round, lineJoin: .round, miterLimit: 10))
    context.setFillColor(ink)
    context.fillPath()

    // The cell, on the letter's baseline, like a cursor after it.
    let cell = CGRect(x: 676, y: center.y - radius - weight / 2, width: 128, height: 128)
    context.addPath(CGPath(roundedRect: cell, cornerWidth: 30, cornerHeight: 30, transform: nil))
    context.setFillColor(accent)
    context.fillPath()

    // A hairline on the edge, like the borders of the page's cards.
    context.addPath(shape)
    context.setStrokeColor(edge)
    context.setLineWidth(4)
    context.strokePath()
    context.restoreGState()
}

let size = 1024
let context = CGContext(
    data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0,
    space: CGColorSpace(name: CGColorSpace.sRGB)!,
    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
drawIcon(in: context)
guard
    let image = context.makeImage(),
    let destination = CGImageDestinationCreateWithURL(
        output as CFURL, "public.png" as CFString, 1, nil)
else { fatalError("cannot draw the icon") }
CGImageDestinationAddImage(destination, image, nil)
guard CGImageDestinationFinalize(destination) else { fatalError("cannot write \(output.path)") }

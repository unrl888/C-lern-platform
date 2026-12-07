import AppKit

/// The colours of the web interface (`src/clern/web/static/css/app.css`), light and dark,
/// so that the window's own screens look like its pages.
enum Palette {
    static let background = dynamic(light: rgb(0xffffff), dark: rgb(0x0d1117))
    static let surface = dynamic(light: rgb(0xf6f8fa), dark: rgb(0x161b22))
    static let text = dynamic(light: rgb(0x1f2328), dark: rgb(0xe6edf3))
    static let muted = dynamic(light: rgb(0x59636e), dark: rgb(0x9198a1))
    static let border = dynamic(light: rgb(0x1f2328, 0.12), dark: rgb(0xf0f6fc, 0.10))
    static let warning = dynamic(light: rgb(0xbf8700), dark: rgb(0xd29922))
    /// The backdrop of every page: a green glow at the top left, a blue one at the top
    /// right, and a grid of faint dots.
    static let glowGreen = dynamic(light: rgb(0x8fb8ae, 0.38), dark: rgb(0x27524b, 0.42))
    static let glowBlue = dynamic(light: rgb(0x0969da, 0.06), dark: rgb(0x1f6feb, 0.13))
    static let dots = dynamic(light: rgb(0x1f2328, 0.07), dark: rgb(0xf0f6fc, 0.06))

    static func rgb(_ hex: Int, _ alpha: CGFloat = 1) -> NSColor {
        NSColor(
            srgbRed: CGFloat((hex >> 16) & 0xff) / 255, green: CGFloat((hex >> 8) & 0xff) / 255,
            blue: CGFloat(hex & 0xff) / 255, alpha: alpha)
    }

    private static func dynamic(light: NSColor, dark: NSColor) -> NSColor {
        NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? dark : light
        }
    }
}

/// The page backdrop of the web interface, drawn natively.
class BackdropView: NSView {
    override var isFlipped: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        Palette.background.setFill()
        dirtyRect.fill()
        guard let context = NSGraphicsContext.current?.cgContext else { return }
        // CSS: radial-gradient(<rx> <ry> at <x> <y>, <colour>, transparent 62%).
        if effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua {
            let corner = CGPoint(x: bounds.width * 0.04, y: -bounds.height * 0.06)
            glow(context, Palette.glowGreen, at: corner, radii: CGSize(width: 900, height: 520))
        } else {
            glow(context, Palette.glowGreen, at: .zero, radii: CGSize(width: 520, height: 320))
        }
        glow(
            context, Palette.glowBlue, at: CGPoint(x: bounds.maxX, y: 0),
            radii: CGSize(width: 760, height: 460))
        Palette.dots.setFill()
        let step: CGFloat = 22
        var y = (dirtyRect.minY / step).rounded(.down) * step
        while y <= dirtyRect.maxY {
            var x = (dirtyRect.minX / step).rounded(.down) * step
            while x <= dirtyRect.maxX {
                NSBezierPath(ovalIn: NSRect(x: x - 1, y: y - 1, width: 2, height: 2)).fill()
                x += step
            }
            y += step
        }
    }

    private func glow(_ context: CGContext, _ color: NSColor, at center: CGPoint, radii: CGSize) {
        guard
            let gradient = CGGradient(
                colorsSpace: CGColorSpace(name: CGColorSpace.sRGB),
                colors: [color.cgColor, color.withAlphaComponent(0).cgColor] as CFArray,
                locations: [0, 0.62])
        else { return }
        context.saveGState()
        context.translateBy(x: center.x, y: center.y)
        context.scaleBy(x: 1, y: radii.height / radii.width)
        context.drawRadialGradient(
            gradient, startCenter: .zero, startRadius: 0, endCenter: .zero,
            endRadius: radii.width, options: [])
        context.restoreGState()
    }

    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        needsDisplay = true
    }
}

/// Shown while the supervisor starts: the icon, the name, a spinner and what is going on.
final class LaunchView: BackdropView {
    private let message = Label.body("")
    private let spinner = NSProgressIndicator()

    init() {
        super.init(frame: .zero)
        let icon = NSImageView(image: NSApp.applicationIconImage ?? NSImage())
        icon.imageScaling = .scaleProportionallyUpOrDown
        icon.widthAnchor.constraint(equalToConstant: 128).isActive = true
        icon.heightAnchor.constraint(equalToConstant: 128).isActive = true
        spinner.style = .spinning
        spinner.controlSize = .small
        spinner.isDisplayedWhenStopped = false

        let stack = NSStackView(views: [icon, Label.title("C-lern", size: 28), spinner, message])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        stack.setCustomSpacing(4, after: icon)
        stack.setCustomSpacing(22, after: stack.views[1])
        center(stack, in: self, width: 460)
        message.preferredMaxLayoutWidth = 460
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    func show(message text: String?) {
        message.stringValue = text ?? "Запускаем C-lern…"
    }

    override var isHidden: Bool {
        didSet { isHidden ? spinner.stopAnimation(nil) : spinner.startAnimation(nil) }
    }
}

/// Shown when C-lern cannot run: what happened, the technical detail, and what to do.
final class FailureView: BackdropView {
    let retryButton = NSButton(title: "Повторить", target: nil, action: nil)
    let logsButton = NSButton(title: "Открыть журналы", target: nil, action: nil)
    private let title = Label.title("", size: 22)
    private let message = Label.body("")
    private let detailBox = DetailBox()

    init() {
        super.init(frame: .zero)
        let symbol = NSImage(
            systemSymbolName: "exclamationmark.triangle.fill", accessibilityDescription: nil)
        let icon = NSImageView(image: symbol ?? NSImage())
        icon.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 40, weight: .regular)
        icon.contentTintColor = Palette.warning
        retryButton.keyEquivalent = "\r"
        retryButton.controlSize = .large
        logsButton.controlSize = .large
        let buttons = NSStackView(views: [logsButton, retryButton])
        buttons.spacing = 12

        let stack = NSStackView(views: [icon, title, message, detailBox, buttons])
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 12
        stack.setCustomSpacing(16, after: icon)
        stack.setCustomSpacing(20, after: message)
        stack.setCustomSpacing(24, after: detailBox)
        center(stack, in: self, width: DetailBox.width)
        message.preferredMaxLayoutWidth = DetailBox.width - 40
        detailBox.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    func show(title text: String, message: String, detail: String?) {
        title.stringValue = text
        self.message.stringValue = message
        detailBox.text = detail ?? ""
        detailBox.isHidden = detail == nil
    }
}

/// Covers the page while the server does not answer; the page underneath cannot be used.
final class OverlayView: NSView {
    private let spinner = NSProgressIndicator()

    init(message: String) {
        super.init(frame: .zero)
        spinner.style = .spinning
        spinner.controlSize = .small
        let label = Label.body(message)
        let pill = PillView()
        let row = NSStackView(views: [spinner, label])
        row.spacing = 10
        row.edgeInsets = NSEdgeInsets(top: 12, left: 18, bottom: 12, right: 20)
        pill.addSubview(row)
        row.translatesAutoresizingMaskIntoConstraints = false
        pin(row, to: pill)
        center(pill, in: self, width: nil)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override func draw(_ dirtyRect: NSRect) {
        Palette.background.withAlphaComponent(0.72).setFill()
        dirtyRect.fill()
    }

    override func hitTest(_ point: NSPoint) -> NSView? {
        isHidden ? nil : self  // swallow clicks meant for the page underneath
    }

    override var isHidden: Bool {
        didSet { isHidden ? spinner.stopAnimation(nil) : spinner.startAnimation(nil) }
    }
}

/// A rounded box in the colours of the page's cards.
private class PillView: NSView {
    var radius: CGFloat = 10

    override func draw(_ dirtyRect: NSRect) {
        let path = NSBezierPath(
            roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: radius, yRadius: radius)
        Palette.surface.setFill()
        path.fill()
        Palette.border.setStroke()
        path.stroke()
    }
}

/// The technical detail: monospaced, selectable, as tall as its text up to a limit,
/// scrollable beyond it.
private final class DetailBox: PillView {
    /// The width the failure screen gives the box (its window is at least 900 points wide).
    static let width: CGFloat = 600
    private let textView = NSTextView()
    private lazy var height = heightAnchor.constraint(equalToConstant: 44)

    var text: String {
        get { textView.string }
        set {
            textView.string = newValue
            let padding = textView.textContainer?.lineFragmentPadding ?? 5
            let room = NSSize(
                width: Self.width - 2 - 16 - 2 * padding, height: .greatestFiniteMagnitude)
            let font = textView.font ?? .monospacedSystemFont(ofSize: 11.5, weight: .regular)
            let needed = (newValue as NSString).boundingRect(
                with: room, options: [.usesLineFragmentOrigin], attributes: [.font: font]
            ).height
            height.constant = min(max(needed.rounded(.up) + 16 + 2, 44), 240)
        }
    }

    init() {
        super.init(frame: .zero)
        radius = 8
        textView.isEditable = false
        textView.isSelectable = true
        textView.drawsBackground = false
        textView.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
        textView.textColor = Palette.text
        textView.textContainerInset = NSSize(width: 8, height: 8)
        textView.isVerticallyResizable = true
        textView.autoresizingMask = [.width]
        textView.textContainer?.widthTracksTextView = true
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.documentView = textView
        addSubview(scroll)
        scroll.translatesAutoresizingMaskIntoConstraints = false
        pin(scroll, to: self, inset: 1)
        height.isActive = true
    }

    required init?(coder: NSCoder) { fatalError("not used") }
}

@MainActor
enum Label {
    static func title(_ text: String, size: CGFloat) -> NSTextField {
        let label = NSTextField(labelWithString: text)
        label.font = .systemFont(ofSize: size, weight: .semibold)
        label.textColor = Palette.text
        label.alignment = .center
        return label
    }

    static func body(_ text: String) -> NSTextField {
        let label = NSTextField(wrappingLabelWithString: text)
        label.font = .systemFont(ofSize: 13)
        label.textColor = Palette.muted
        label.alignment = .center
        label.isSelectable = false
        return label
    }
}

/// Pins `view` to the edges of `container`.
@MainActor
func pin(_ view: NSView, to container: NSView, inset: CGFloat = 0) {
    view.translatesAutoresizingMaskIntoConstraints = false
    NSLayoutConstraint.activate([
        view.leadingAnchor.constraint(equalTo: container.leadingAnchor, constant: inset),
        view.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -inset),
        view.topAnchor.constraint(equalTo: container.topAnchor, constant: inset),
        view.bottomAnchor.constraint(equalTo: container.bottomAnchor, constant: -inset),
    ])
}

/// Adds `view` to `container`, centred, slightly above the middle, at most `width` wide.
@MainActor
private func center(_ view: NSView, in container: NSView, width: CGFloat?) {
    container.addSubview(view)
    view.translatesAutoresizingMaskIntoConstraints = false
    let lift = view.centerYAnchor.constraint(equalTo: container.centerYAnchor, constant: -20)
    lift.priority = .defaultHigh
    NSLayoutConstraint.activate([
        view.centerXAnchor.constraint(equalTo: container.centerXAnchor),
        lift,
        view.topAnchor.constraint(greaterThanOrEqualTo: container.topAnchor, constant: 24),
        view.leadingAnchor.constraint(greaterThanOrEqualTo: container.leadingAnchor, constant: 24),
    ])
    if let width {
        let preferred = view.widthAnchor.constraint(equalToConstant: width)
        preferred.priority = .defaultHigh
        preferred.isActive = true
    }
}

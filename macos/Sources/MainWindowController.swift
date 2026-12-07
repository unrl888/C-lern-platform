import AppKit

/// The one window. It shows the launch screen, the failure screen or the pages, and
/// carries out the View and Go menus.
@MainActor
final class MainWindowController: NSWindowController, NSWindowDelegate, NSMenuItemValidation {
    enum Screen: String { case launch, pages, failure }

    let web = WebController()
    let launchView = LaunchView()
    let failureView = FailureView()
    private(set) var screen = Screen.launch
    /// Whether the pages have been shown since the supervisor was last started.
    private(set) var hasShownPages = false

    var onRetry: () -> Void = {}
    var onOpenLogs: () -> Void = {}
    var onScreenChange: (Screen) -> Void = { _ in }

    /// Shown, when it matters, in the window's subtitle.
    var sandbox = SupervisorStatus.Sandbox.off {
        didSet { updateSubtitle() }
    }

    init() {
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1200, height: 800),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "C-lern"
        window.contentMinSize = NSSize(width: 900, height: 600)
        window.collectionBehavior.insert(.fullScreenPrimary)
        window.tabbingMode = .disallowed
        window.backgroundColor = Palette.background
        window.isReleasedWhenClosed = false
        window.center()
        window.setFrameAutosaveName("C-lern")  // restores the saved frame, if any
        super.init(window: window)
        window.delegate = self

        let content = NSView()
        window.contentView = content
        for view in [web.view, launchView, failureView] {
            content.addSubview(view)
            pin(view, to: content)
        }
        failureView.retryButton.target = self
        failureView.retryButton.action = #selector(retry(_:))
        failureView.logsButton.target = self
        failureView.logsButton.action = #selector(openLogs(_:))
        web.onLoaded = { [weak self] in self?.show(.pages) }
        web.onTitleChange = { [weak self] in self?.updateTitle() }
        show(.launch)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    // MARK: - Screens

    func showLaunch(message: String?) {
        launchView.show(message: message)
        show(.launch)
    }

    /// Loads the pages at `url` out of sight; they replace the launch screen once loaded.
    func openPages(at url: URL) {
        web.open(url)
    }

    func showFailure(title: String, message: String, detail: String?) {
        web.close()
        failureView.show(title: title, message: message, detail: detail)
        show(.failure)
    }

    /// Before the supervisor is started again: its pages are gone.
    func forgetPages() {
        web.close()
        hasShownPages = false
    }

    private func show(_ next: Screen) {
        let previous = screen
        screen = next
        web.view.isHidden = next != .pages
        failureView.isHidden = next != .failure
        if previous == .launch, next == .pages {
            // Let the launch screen fade into the page.
            NSAnimationContext.runAnimationGroup { context in
                context.duration = 0.25
                launchView.animator().alphaValue = 0
            } completionHandler: { [weak self] in
                MainActor.assumeIsolated { self?.finishFade() }
            }
        } else {
            launchView.alphaValue = 1
            launchView.isHidden = next != .launch
        }
        switch next {
        case .pages:
            hasShownPages = true
            window?.makeFirstResponder(web.webView)
        case .failure:
            window?.makeFirstResponder(failureView.retryButton)
        case .launch:
            window?.makeFirstResponder(nil)
        }
        updateTitle()
        if previous != next {
            AppLog.write("screen: \(next.rawValue)")
            onScreenChange(next)
        }
    }

    private func finishFade() {
        guard screen == .pages else { return }
        launchView.isHidden = true
        launchView.alphaValue = 1
    }

    private func updateTitle() {
        let title = screen == .pages ? web.webView.title : nil
        window?.title = title.flatMap { $0.isEmpty ? nil : $0 } ?? "C-lern"
    }

    private func updateSubtitle() {
        let text =
            switch sandbox {
            case .starting: "Песочница запускается…"
            case .failed: "Песочница недоступна"
            case .ready, .off: ""
            }
        guard let window, window.subtitle != text else { return }
        window.subtitle = text
        AppLog.write("subtitle: \(text.isEmpty ? "(none)" : text)")
    }

    // MARK: - Actions

    @objc func retry(_ sender: Any?) { onRetry() }
    @objc func openLogs(_ sender: Any?) { onOpenLogs() }
    @objc func reloadPage(_ sender: Any?) { web.reload() }
    @objc func zoomIn(_ sender: Any?) { web.zoomIn() }
    @objc func zoomOut(_ sender: Any?) { web.zoomOut() }
    @objc func resetZoom(_ sender: Any?) { web.resetZoom() }
    @objc func navigateBack(_ sender: Any?) { web.webView.goBack() }
    @objc func navigateForward(_ sender: Any?) { web.webView.goForward() }
    @objc func goHome(_ sender: Any?) { web.goHome() }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        let pages = screen == .pages
        switch item.action {
        case #selector(navigateBack(_:)): return pages && web.webView.canGoBack
        case #selector(navigateForward(_:)): return pages && web.webView.canGoForward
        case #selector(reloadPage(_:)), #selector(goHome(_:)): return pages
        case #selector(zoomIn(_:)): return pages && web.canZoomIn
        case #selector(zoomOut(_:)): return pages && web.canZoomOut
        case #selector(resetZoom(_:)): return pages && web.isZoomed
        default: return true
        }
    }

    // MARK: - NSWindowDelegate

    /// Closing the window quits the application, and with it everything it started.
    func windowWillClose(_ notification: Notification) {
        NSApp.terminate(nil)
    }
}

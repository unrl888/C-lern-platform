import AppKit
import WebKit

/// The pages. Only the supervisor's own origin is shown; everything else opens in the
/// default browser. While the server restarts, the page is covered and loading is retried.
@MainActor
final class WebController: NSObject, WKNavigationDelegate, WKUIDelegate {
    enum Route { case inside, outside, blocked }

    let view = NSView()
    let webView: WKWebView
    private let overlay = OverlayView(message: "Сервер перезапускается…")

    /// The supervisor's address; nil while there is none.
    private(set) var home: URL?
    /// Whether a page from `home` has been shown.
    private(set) var hasLoaded = false
    /// The JavaScript dialog on screen, if any.
    private(set) weak var presentedAlert: NSAlert?
    /// Whether the page is covered while the server does not answer.
    var isWaitingForServer: Bool { !overlay.isHidden }
    private var failingSince: Date?
    private var retry: Task<Void, Never>?
    private var titleObservation: NSKeyValueObservation?

    /// The first page from `home` has been loaded.
    var onLoaded: () -> Void = {}
    /// The server has not answered for `patience` seconds.
    var onGiveUp: (Failure) -> Void = { _ in }
    var onTitleChange: () -> Void = {}

    static let retryInterval = Duration.seconds(1)
    static let patience: TimeInterval = 30
    static let zoomSteps: [CGFloat] = [0.5, 0.67, 0.75, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2, 2.5, 3]
    private static let zoomKey = "PageZoom"

    override init() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .default()
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString")
        configuration.applicationNameForUserAgent = "C-lern/\(version as? String ?? "dev")"
        webView = WKWebView(frame: .zero, configuration: configuration)
        super.init()
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        webView.underPageBackgroundColor = Palette.background
        let zoom = UserDefaults.standard.double(forKey: Self.zoomKey)
        webView.pageZoom = zoom > 0 ? zoom : 1
        titleObservation = webView.observe(\.title) { [weak self] _, _ in
            MainActor.assumeIsolated { self?.onTitleChange() }
        }
        view.addSubview(webView)
        pin(webView, to: view)
        view.addSubview(overlay)
        pin(overlay, to: view)
        overlay.isHidden = true
    }

    // MARK: - What the window asks for

    /// Shows the pages at `url`. Nothing to do when they are already there or on their way.
    func open(_ url: URL) {
        if let home, let origin = Origin(home), origin == Origin(url) { return }
        home = url
        hasLoaded = false
        failingSince = nil
        load(url)
    }

    /// Forgets the pages; the next supervisor reports its address again.
    func close() {
        home = nil
        hasLoaded = false
        failingSince = nil
        retry?.cancel()
        overlay.isHidden = true
        webView.stopLoading()
    }

    func goHome() {
        if let home { load(home) }
    }

    func reload() {
        if webView.url == nil, let home { load(home) } else { webView.reload() }
    }

    var canZoomIn: Bool { webView.pageZoom < Self.zoomSteps[Self.zoomSteps.count - 1] - 0.001 }
    var canZoomOut: Bool { webView.pageZoom > Self.zoomSteps[0] + 0.001 }
    var isZoomed: Bool { abs(webView.pageZoom - 1) > 0.001 }
    func zoomIn() { setZoom(Self.zoomSteps.first { $0 > webView.pageZoom + 0.001 }) }
    func zoomOut() { setZoom(Self.zoomSteps.last { $0 < webView.pageZoom - 0.001 }) }
    func resetZoom() { setZoom(1) }

    private func setZoom(_ value: CGFloat?) {
        guard let value else { return }
        webView.pageZoom = value
        UserDefaults.standard.set(Double(value), forKey: Self.zoomKey)
    }

    /// Where a link to `url` goes: into this window, to the default browser, or nowhere.
    func route(_ url: URL?) -> Route {
        guard let url, let scheme = url.scheme?.lowercased() else { return .blocked }
        if scheme == "about" { return .inside }  // about:blank and about:srcdoc frames
        // Without an address (launching, failed) nothing goes anywhere: what is left of
        // the previous pages must not send the learner to the browser.
        guard let home else { return .blocked }
        switch scheme {
        case "http", "https":
            if let origin = Origin(url), origin == Origin(home) { return .inside }
            return .outside
        case "mailto":
            return .outside
        default:
            return .blocked
        }
    }

    private func load(_ url: URL) {
        retry?.cancel()
        webView.load(URLRequest(url: url, cachePolicy: .useProtocolCachePolicy, timeoutInterval: 15))
    }

    private func openOutside(_ url: URL) {
        AppLog.write("opening in the browser: \(url.absoluteString)")
        NSWorkspace.shared.open(url)
    }

    // MARK: - WKNavigationDelegate

    func webView(
        _ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void
    ) {
        let url = navigationAction.request.url
        switch route(url) {
        case .inside where navigationAction.targetFrame == nil:
            // target="_blank": there is one window, the page opens in it.
            if url?.scheme?.lowercased() != "about" { webView.load(navigationAction.request) }
            decisionHandler(.cancel)
        case .inside:
            decisionHandler(.allow)
        case .outside:
            // Only what the learner opens; a foreign frame inside a page is just dropped.
            if let url, navigationAction.targetFrame?.isMainFrame != false { openOutside(url) }
            decisionHandler(.cancel)
        case .blocked:
            AppLog.write("blocked a navigation to \(url?.absoluteString ?? "nothing")")
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if failingSince != nil { AppLog.write("the server answers again") }
        failingSince = nil
        overlay.isHidden = true
        if home != nil, !hasLoaded {
            hasLoaded = true
            onLoaded()
        }
    }

    func webView(
        _ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: any Error
    ) {
        notAnswering(error as NSError)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: any Error) {
        AppLog.write("a page failed to load: \(error.localizedDescription)")
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        AppLog.write("the page's process ended; loading it again")
        if webView.url == nil { goHome() } else { webView.reload() }
    }

    /// A page could not be loaded: most likely the server is being restarted by the
    /// supervisor. Cover the page and try again every second, up to `patience`.
    private func notAnswering(_ error: NSError) {
        // Replaced by another navigation, or stopped on purpose: not a failure.
        if error.domain == NSURLErrorDomain, error.code == NSURLErrorCancelled { return }
        if error.domain == "WebKitErrorDomain", error.code == 102 { return }
        guard let home else { return }
        let failed = error.userInfo[NSURLErrorFailingURLErrorKey] as? URL
        let url = failed.flatMap { route($0) == .inside ? $0 : nil } ?? home

        let now = Date()
        let since = failingSince ?? now
        if failingSince == nil {
            failingSince = now
            AppLog.write("the server does not answer, retrying: \(error.localizedDescription)")
        }
        overlay.isHidden = !hasLoaded
        guard now.timeIntervalSince(since) < Self.patience else {
            failingSince = nil
            overlay.isHidden = true
            onGiveUp(
                Failure(
                    message: "Сервер C-lern не отвечает.",
                    detail: "\(url.absoluteString): \(error.localizedDescription) "
                        + "(\(error.domain) \(error.code)), for \(Int(Self.patience)) seconds."))
            return
        }
        retry = Task { [weak self] in
            try? await Task.sleep(for: Self.retryInterval)
            if !Task.isCancelled { self?.load(url) }
        }
    }

    // MARK: - WKUIDelegate

    func webView(
        _ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        // window.open(): one window here too.
        let url = navigationAction.request.url
        switch route(url) {
        case .inside where url?.scheme?.lowercased() != "about":
            webView.load(navigationAction.request)
        case .outside:
            if let url { openOutside(url) }
        default:
            break
        }
        return nil
    }

    func webView(
        _ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping @MainActor @Sendable () -> Void
    ) {
        let alert = makeAlert(message, buttons: ["OK"])
        present(alert) { _ in completionHandler() }
    }

    func webView(
        _ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping @MainActor @Sendable (Bool) -> Void
    ) {
        let alert = makeAlert(message, buttons: ["OK", "Отмена"])
        present(alert) { response in completionHandler(response == .alertFirstButtonReturn) }
    }

    func webView(
        _ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?, initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping @MainActor @Sendable (String?) -> Void
    ) {
        let alert = makeAlert(prompt, buttons: ["OK", "Отмена"])
        let field = NSTextField(string: defaultText ?? "")
        field.frame = NSRect(x: 0, y: 0, width: 300, height: 24)
        alert.accessoryView = field
        alert.window.initialFirstResponder = field
        present(alert) { response in
            completionHandler(response == .alertFirstButtonReturn ? field.stringValue : nil)
        }
    }

    func webView(
        _ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping @MainActor @Sendable ([URL]?) -> Void
    ) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        guard let window = webView.window else {
            completionHandler(panel.runModal() == .OK ? panel.urls : nil)
            return
        }
        panel.beginSheetModal(for: window) { response in
            completionHandler(response == .OK ? panel.urls : nil)
        }
    }

    private func makeAlert(_ text: String, buttons: [String]) -> NSAlert {
        let alert = NSAlert()
        alert.messageText = text
        buttons.forEach { alert.addButton(withTitle: $0) }
        return alert
    }

    private func present(
        _ alert: NSAlert, then done: @escaping (NSApplication.ModalResponse) -> Void
    ) {
        presentedAlert = alert
        if let window = webView.window {
            alert.beginSheetModal(for: window, completionHandler: done)
        } else {
            done(alert.runModal())
        }
    }
}

/// Scheme, host and port: what decides whether a page belongs in the window.
struct Origin: Equatable {
    var scheme: String
    var host: String
    var port: Int

    init?(_ url: URL) {
        guard let scheme = url.scheme?.lowercased(), let host = url.host?.lowercased() else {
            return nil
        }
        self.scheme = scheme
        self.host = host
        port = url.port ?? (scheme == "https" ? 443 : 80)
    }
}

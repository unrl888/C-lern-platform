import AppKit
import WebKit

/// A hidden check for development, `--self-test [--linger S] [--snapshots DIR]`: drives the
/// window the way a person would, writes what it sees to the log, saves pictures of the
/// screens in both appearances, and quits. It never takes the keyboard focus. Meant for
/// the test page of `macos/dev/fake-supervisor.py`.
@MainActor
final class SelfTest {
    private let snapshots: URL?
    private let linger: Duration
    private weak var window: MainWindowController?
    private var failures = 0

    static func fromArguments(_ arguments: [String]) -> SelfTest? {
        guard arguments.contains("--self-test") else { return nil }
        func value(_ name: String) -> String? {
            guard let index = arguments.firstIndex(of: name), index + 1 < arguments.count
            else { return nil }
            return arguments[index + 1]
        }
        return SelfTest(
            snapshots: value("--snapshots").map { URL(fileURLWithPath: $0, isDirectory: true) },
            linger: .seconds(Double(value("--linger") ?? "") ?? 3))
    }

    private init(snapshots: URL?, linger: Duration) {
        self.snapshots = snapshots
        self.linger = linger
    }

    func attach(to window: MainWindowController) {
        self.window = window
        window.onScreenChange = { [weak self] screen in
            if screen == .failure { self?.failures += 1 }
        }
        Task { await run() }
    }

    /// Waits for the pages or a failure. The pages are checked once; the first failure is
    /// answered with «Повторить», the second one ends the test.
    private func run() async {
        log("started")
        let deadline = ContinuousClock.now + .seconds(120)
        await pause(.milliseconds(600))
        await snapshot("launch")
        var handled = 0
        var pagesChecked = false
        var quitAt: ContinuousClock.Instant?
        var nextReload = ContinuousClock.now
        var overlaySeen = false
        while let window {
            if failures > handled {
                handled = failures
                log("failure screen: \(texts(in: window.failureView).joined(separator: " | "))")
                await snapshot("failure-\(handled)")
                guard handled == 1 else { break }
                log("pressing «Повторить»")
                window.failureView.retryButton.performClick(nil)
            } else if window.screen == .pages, !pagesChecked {
                pagesChecked = true
                await checkPages()
                quitAt = .now + linger
            } else if let quitAt, .now >= quitAt {
                await checkSandboxAlert()
                break
            } else if window.screen == .pages, window.web.isWaitingForServer, !overlaySeen {
                overlaySeen = true
                log("the page is covered: the server does not answer")
                await snapshot("overlay")
            } else if window.screen == .pages, pagesChecked, !window.web.isWaitingForServer,
                .now >= nextReload
            {
                // While lingering, reload now and then, as a person clicking around would.
                nextReload = .now + .seconds(2)
                menu("Обновить")
            } else if .now >= deadline {
                log("timed out on screen \(window.screen.rawValue)")
                break
            }
            await pause(.milliseconds(100))
        }
        log("subtitle at the end: \(self.window?.window?.subtitle ?? "-")")
        // As the learner would: closing the window quits.
        if let window = window?.window {
            log("closing the window")
            window.performClose(nil)
        } else {
            log("quitting")
            NSApp.terminate(nil)
        }
    }

    private func checkPages() async {
        guard let window else { return }
        let web = window.web
        let view = web.webView
        var url: String { view.url?.absoluteString ?? "-" }
        log("pages shown: url=\(url) window title=\(window.window?.title ?? "-")")
        log("menus: " + menuSummary())
        let editActions = [
            "cut:", "copy:", "paste:", "pasteAsPlainText:", "delete:", "selectAll:", "undo:", "redo:",
        ].map { action in
            let selector = Selector(action)
            if view.responds(to: selector) { return "\(action) web view" }
            if window.window?.responds(to: selector) == true { return "\(action) window" }
            return "\(action) nobody"
        }
        log("edit actions handled by: \(editActions.joined(separator: ", "))")

        // Each step drives the page; they stop as soon as the pages are gone.
        let steps: [() async -> Void] = [
            {
                let script =
                    "[document.title, location.href, matchMedia('(prefers-color-scheme: dark)')"
                    + ".matches ? 'dark' : 'light'].join(' | ')"
                self.log("page says: " + (await self.js(script)))
            },
            {
                guard let home = web.home else { return }
                for link in [
                    home.absoluteString + "second", "https://example.com/",
                    "mailto:someone@example.com", "file:///etc/hosts",
                    "http://localhost:\(home.port ?? 80)/", "about:blank",
                ] {
                    self.log("route \(link) -> \(web.route(URL(string: link)))")
                }
            },
            {
                self.log("zoom \(view.pageZoom)")
                for title in ["Увеличить", "Увеличить", "Уменьшить", "Исходный размер", "Уменьшить"] {
                    self.menu(title)
                    let saved = UserDefaults.standard.double(forKey: "PageZoom")
                    self.log("zoom \(view.pageZoom), saved \(saved)")
                }
                self.menu("Исходный размер")
            },
            {
                await self.click("second")
                self.log("after a click on a link: \(url) title=\(window.window?.title ?? "-")")
            },
            { await self.menuAndLog("Назад", url: { url }) },
            { await self.menuAndLog("Вперёд", url: { url }) },
            { await self.menuAndLog("На главную", url: { url }) },
            {
                await self.click("blank-inside")
                self.log("after a target=_blank link to the same origin: \(url)")
            },
            { await self.menuAndLog("Обновить", url: { url }) },
            { await self.menuAndLog("На главную", url: { url }) },
            {
                let script = "alert('Проверка alert'); 'closed'"
                self.log("alert -> " + (await self.answerDialog(script, button: 0)))
            },
            {
                let script = "String(confirm('Проверка confirm'))"
                self.log("confirm OK -> " + (await self.answerDialog(script, button: 0)))
                self.log("confirm Отмена -> " + (await self.answerDialog(script, button: 1)))
            },
            {
                let script = "String(prompt('Проверка prompt', 'ответ'))"
                let answer = await self.answerDialog(script, typing: "сорок два", button: 0)
                self.log("prompt -> " + answer)
            },
            { await self.snapshot("pages") },
        ]
        for step in steps {
            guard self.window?.screen == .pages else {
                log("the pages are gone; the page checks stop here")
                return
            }
            await step()
        }
    }

    private func menuAndLog(_ title: String, url: () -> String) async {
        menu(title)
        await pause(.milliseconds(800))
        log("after «\(title)»: \(url())")
    }

    /// Help › «Состояние песочницы…»: reads the alert, then closes it.
    private func checkSandboxAlert() async {
        guard let window = window?.window else { return }
        menu("Состояние песочницы…")
        await pause(.milliseconds(600))
        guard let sheet = window.attachedSheet, let content = sheet.contentView else {
            log("sandbox alert: no sheet")
            return
        }
        log("sandbox alert: \(texts(in: content).joined(separator: " | "))")
        buttons(in: content).first { $0.title == "OK" }?.performClick(nil)
        await pause(.milliseconds(400))
    }

    // MARK: - Helpers

    private func log(_ message: String) {
        AppLog.write("self-test: \(message)")
    }

    private func pause(_ duration: Duration) async {
        try? await Task.sleep(for: duration)
    }

    private func js(_ source: String) async -> String {
        guard let view = window?.web.webView else { return "no web view" }
        return await withCheckedContinuation { continuation in
            view.evaluateJavaScript(source) { result, error in
                let text =
                    if let error { "error: \(error.localizedDescription)" } else {
                        result.map { "\($0)" } ?? "nil"
                    }
                continuation.resume(returning: text)
            }
        }
    }

    private func click(_ id: String) async {
        _ = await js("document.getElementById('\(id)').click(); 'clicked'")
        await pause(.milliseconds(1000))
    }

    /// Runs `source`, which opens a JavaScript dialog, answers it, and returns the result.
    private func answerDialog(
        _ source: String, typing text: String? = nil, button: Int
    ) async -> String {
        async let result = js(source)
        await pause(.milliseconds(700))
        guard let alert = window?.web.presentedAlert, alert.window.isVisible else {
            return "no dialog appeared; " + (await result)
        }
        let sheet = window?.window?.attachedSheet == alert.window
        log("dialog «\(alert.messageText)» shown\(sheet ? " as a sheet" : "")")
        if let text, let field = alert.accessoryView as? NSTextField { field.stringValue = text }
        alert.buttons[button].performClick(nil)
        return await result
    }

    private func menu(_ title: String) {
        guard let item = find(title, in: NSApp.mainMenu) else {
            log("no menu item «\(title)»")
            return
        }
        let enabled = (item.target as? NSMenuItemValidation)?.validateMenuItem(item) ?? true
        guard enabled, let action = item.action else {
            log("menu «\(title)» is disabled")
            return
        }
        NSApp.sendAction(action, to: item.target, from: item)
    }

    private func find(_ title: String, in menu: NSMenu?) -> NSMenuItem? {
        for item in menu?.items ?? [] {
            if item.title == title, !item.isHidden { return item }
            if let found = find(title, in: item.submenu) { return found }
        }
        return nil
    }

    private func menuSummary() -> String {
        (NSApp.mainMenu?.items ?? []).map { top in
            let items = (top.submenu?.items ?? []).filter { !$0.isSeparatorItem && !$0.isHidden }
                .map { item in
                    let key = item.keyEquivalent.isEmpty ? "" : " [\(shortcut(item))]"
                    return item.title + key
                }
            return "\(top.title): \(items.joined(separator: ", "))"
        }.joined(separator: " || ")
    }

    private func shortcut(_ item: NSMenuItem) -> String {
        let mask = item.keyEquivalentModifierMask
        let marks: [(NSEvent.ModifierFlags, String)] = [
            (.control, "⌃"), (.option, "⌥"), (.shift, "⇧"), (.command, "⌘"),
        ]
        return marks.filter { mask.contains($0.0) }.map(\.1).joined() + item.keyEquivalent.uppercased()
    }

    private func texts(in view: NSView) -> [String] {
        var found: [String] = []
        if let field = view as? NSTextField, !field.stringValue.isEmpty, !field.isHidden {
            found.append(field.stringValue)
        }
        if let text = view as? NSTextView, !text.string.isEmpty {
            found.append(text.string.replacingOccurrences(of: "\n", with: " ⏎ "))
        }
        for child in view.subviews where !child.isHidden {
            found += texts(in: child)
        }
        return found
    }

    private func buttons(in view: NSView) -> [NSButton] {
        (view as? NSButton).map { [$0] } ?? view.subviews.flatMap(buttons(in:))
    }

    // MARK: - Pictures

    /// Saves the window in the light and the dark appearance: its content and, separately,
    /// the whole frame with the title bar (the page itself only shows up in the former).
    private func snapshot(_ name: String) async {
        guard let snapshots, let window, let content = window.window?.contentView else { return }
        try? FileManager.default.createDirectory(at: snapshots, withIntermediateDirectories: true)
        for (look, appearance) in [("light", NSAppearance.Name.aqua), ("dark", .darkAqua)] {
            NSApp.appearance = NSAppearance(named: appearance)
            await pause(.milliseconds(600))
            var image = render(content)
            if window.screen == .pages {
                image = await pageImage(window.web.webView) ?? image
            }
            save(image, as: "\(name)-\(look).png")
            if let frame = content.superview { save(render(frame), as: "\(name)-\(look)-frame.png") }
        }
        NSApp.appearance = nil
        await pause(.milliseconds(300))
    }

    private func render(_ view: NSView) -> Data? {
        guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return nil }
        view.cacheDisplay(in: view.bounds, to: bitmap)
        return bitmap.representation(using: .png, properties: [:])
    }

    private func pageImage(_ view: WKWebView) async -> Data? {
        await withCheckedContinuation { continuation in
            view.takeSnapshot(with: nil) { image, _ in
                let data = image?.tiffRepresentation.flatMap(NSBitmapImageRep.init(data:))?
                    .representation(using: .png, properties: [:])
                continuation.resume(returning: data)
            }
        }
    }

    private func save(_ data: Data?, as name: String) {
        guard let data, let snapshots else { return }
        try? data.write(to: snapshots.appendingPathComponent(name))
    }
}

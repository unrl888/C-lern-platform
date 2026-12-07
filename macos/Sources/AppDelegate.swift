import AppKit

/// Starts the supervisor, turns its status into what the window shows, and stops it on quit.
@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, SupervisorDelegate {
    private let supervisor = Supervisor()
    private var windowController: MainWindowController!
    private let selfTest: SelfTest?
    private var status: SupervisorStatus?
    private var logsDirectory = LaunchDescription.defaultLogsDirectory
    private var restarting = false
    private var quitting = false
    private var signalSources: [DispatchSourceSignal] = []

    /// How long quitting may wait for the supervisor; it finishes its shutdown on its own.
    static let quitPatience: TimeInterval = 0.5
    /// How long a retry waits for the previous supervisor to finish.
    static let restartPatience = Duration.seconds(20)

    init(selfTest: SelfTest?) {
        self.selfTest = selfTest
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        signal(SIGPIPE, SIG_IGN)
        handleTerminationSignals()
        NSWindow.allowsAutomaticWindowTabbing = false
        supervisor.delegate = self

        let controller = MainWindowController()
        windowController = controller
        controller.onRetry = { [weak self] in self?.retry() }
        controller.onOpenLogs = { [weak self] in self?.openLogs(nil) }
        controller.web.onGiveUp = { [weak self] failure in self?.fail(failure) }
        NSApp.mainMenu = MainMenu.make(app: self, window: controller)

        if let selfTest {
            selfTest.attach(to: controller)  // and do not take the focus from whoever has it
            controller.window?.orderFrontRegardless()
        } else {
            controller.showWindow(nil)
            if #available(macOS 14, *) {
                NSApp.activate()
            } else {
                NSApp.activate(ignoringOtherApps: true)
            }
        }
        start()
    }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        quitting = true
        guard supervisor.isRunning else { return .terminateNow }
        let stopped = supervisor.stopAndWait(upTo: Self.quitPatience)
        AppLog.write(stopped ? "the supervisor has stopped" : "the supervisor goes on stopping alone")
        return .terminateNow
    }

    func applicationWillTerminate(_ notification: Notification) {
        supervisor.stop()
        AppLog.write("quit")
    }

    // MARK: - The supervisor

    private func start() {
        status = nil
        windowController.sandbox = .off
        windowController.forgetPages()
        windowController.showLaunch(message: nil)
        do {
            let launch = try LaunchDescription.load()
            logsDirectory = launch.logsDirectory
            AppLog.open(in: logsDirectory)
            AppLog.write("starting: \(launch.command.joined(separator: " "))")
            try supervisor.start(launch)
        } catch {
            AppLog.open(in: logsDirectory)
            fail(error)
        }
    }

    /// The failure screen's «Повторить»: stop what is left, then start again.
    private func retry() {
        guard !restarting, !quitting else { return }
        AppLog.write("retry")
        windowController.forgetPages()
        windowController.showLaunch(message: "Перезапускаем C-lern…")
        guard supervisor.isRunning else { return start() }
        restarting = true
        supervisor.stop()
        supervisor.whenStopped(within: Self.restartPatience) { [weak self] in
            self?.restarting = false
            self?.start()
        }
    }

    private func fail(_ failure: Failure) {
        let title = windowController.hasShownPages ? "C-lern перестал работать" : "C-lern не запустился"
        AppLog.write("failure: \(failure.message) | \(failure.detail ?? "-")")
        windowController.sandbox = .off
        windowController.showFailure(title: title, message: failure.message, detail: failure.detail)
    }

    func supervisor(_ supervisor: Supervisor, didReport status: SupervisorStatus) {
        let previous = self.status
        self.status = status
        if previous?.phase != status.phase || previous?.sandbox != status.sandbox
            || previous?.url != status.url
        {
            AppLog.write(
                "status: phase=\(status.phase.rawValue) sandbox=\(status.sandbox.rawValue) "
                    + "url=\(status.url?.absoluteString ?? "-") message=\(status.message ?? "-")")
        }
        // A failure screen stays until «Повторить»; only `failed` may replace it.
        guard windowController.screen != .failure || status.phase == .failed, !restarting,
            !quitting
        else { return }

        windowController.sandbox = status.sandbox
        switch status.phase {
        case .starting, .stopping, .stopped:
            if windowController.screen == .launch {
                windowController.showLaunch(message: status.message)
            }
        case .running:
            if let url = status.url {
                windowController.openPages(at: url)
            }
            if windowController.screen == .launch {
                windowController.showLaunch(message: "Открываем C-lern…")
            }
        case .failed:
            fail(Failure(message: status.message ?? "Что-то пошло не так.", detail: status.detail))
        }
    }

    func supervisor(_ supervisor: Supervisor, didExit exit: Supervisor.Exit) {
        guard !exit.expected, !quitting, !restarting else { return }
        // `failed` already explains itself; the supervisor exits after printing it.
        if status?.phase == .failed, windowController.screen == .failure { return }
        let detail = [status?.detail, exit.description, exit.logTail.map { "supervisor.log:\n\($0)" }]
            .compactMap { $0 }
            .joined(separator: "\n\n")
        fail(
            Failure(message: "Служба, которая запускает C-lern, неожиданно завершилась.", detail: detail))
    }

    // MARK: - Help menu

    @objc func openLogs(_ sender: Any?) {
        try? FileManager.default.createDirectory(at: logsDirectory, withIntermediateDirectories: true)
        let log = logsDirectory.appendingPathComponent("supervisor.log")
        if FileManager.default.fileExists(atPath: log.path) {
            NSWorkspace.shared.activateFileViewerSelecting([log])
        } else {
            NSWorkspace.shared.open(logsDirectory)
        }
    }

    @objc func showSandboxStatus(_ sender: Any?) {
        let alert = NSAlert()
        alert.messageText =
            switch status?.sandbox ?? .off {
            case .ready: "Песочница работает: решения проверяются."
            case .starting: "Песочница запускается…"
            case .failed: "Песочница недоступна: решения пока не проверяются."
            case .off: "Песочница не запущена."
            }
        let parts = [status?.message, status?.detail].compactMap { $0 }
        alert.informativeText = parts.isEmpty ? "Других сведений нет." : parts.joined(separator: "\n\n")
        alert.addButton(withTitle: "OK")
        if let window = windowController.window, window.isVisible {
            alert.beginSheetModal(for: window)
        } else {
            alert.runModal()
        }
    }

    // MARK: - Signals

    /// SIGTERM, SIGINT and SIGHUP quit the way ⌘Q does, so the supervisor is told to stop.
    private func handleTerminationSignals() {
        for number in [SIGTERM, SIGINT, SIGHUP] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler {
                MainActor.assumeIsolated {
                    AppLog.write("signal \(number): quitting")
                    NSApp.terminate(nil)
                }
            }
            source.resume()
            signalSources.append(source)
        }
    }
}

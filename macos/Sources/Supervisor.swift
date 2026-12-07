import Foundation

@MainActor
protocol SupervisorDelegate: AnyObject {
    func supervisor(_ supervisor: Supervisor, didReport status: SupervisorStatus)
    func supervisor(_ supervisor: Supervisor, didExit exit: Supervisor.Exit)
}

/// The child process that runs everything else: its status lines come in on standard
/// output, its standard error goes to `supervisor.log`, and its standard input is a pipe
/// whose end of file tells it to shut down. When this application dies, the kernel closes
/// the pipe and the supervisor sees the same end of file.
@MainActor
final class Supervisor {
    struct Exit {
        /// True when the window asked for it (quit or retry).
        var expected: Bool
        var description: String
        /// The last lines the supervisor wrote to its log during this run.
        var logTail: String?
    }

    weak var delegate: SupervisorDelegate?

    /// Counts the processes started; output and exits of an older one are ignored.
    private var generation = 0
    private var process: Process?
    private var input: FileHandle?
    private var stopRequested = false
    private var pending = Data()
    private var outputClosed = false
    private var exited: Exit?
    private var log: (url: URL, start: UInt64)?
    private var waiters: [Int: () -> Void] = [:]
    private var nextWaiter = 0
    /// Signalled by the current process's termination handler, off the main thread.
    private var exitSignal: DispatchSemaphore?

    var isRunning: Bool { process != nil }

    /// Starts the process. One still shutting down after `stop()` is left to finish alone.
    func start(_ launch: LaunchDescription) throws(Failure) {
        abandon()
        generation += 1
        let generation = generation

        let logURL = launch.logsDirectory.appendingPathComponent("supervisor.log")
        let errorLog: FileHandle
        do {
            errorLog = try LogFile.openForAppending(logURL)
        } catch {
            throw Failure(
                message: "Не удалось создать журнал в \(logURL.deletingLastPathComponent().path).",
                detail: "\(logURL.path): \(error)")
        }
        defer { try? errorLog.close() }  // the child has its own copy
        let start = (try? errorLog.seekToEnd()) ?? 0
        let banner = "\n--- C-lern window started the supervisor at \(Date()) ---\n"
        try? errorLog.write(contentsOf: Data(banner.utf8))
        log = (logURL, start)

        let child = Process()
        child.executableURL = launch.executable
        child.arguments = Array(launch.command.dropFirst())
        child.currentDirectoryURL = launch.workingDirectory
        child.environment = launch.childEnvironment
        let stdin = Pipe()
        let stdout = Pipe()
        child.standardInput = stdin
        child.standardOutput = stdout
        child.standardError = errorLog

        stdout.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            if chunk.isEmpty { handle.readabilityHandler = nil }
            DispatchQueue.main.async {
                MainActor.assumeIsolated { self?.receive(chunk, from: generation) }
            }
        }
        let exitSignal = DispatchSemaphore(value: 0)
        child.terminationHandler = { [weak self] finished in
            exitSignal.signal()
            let description =
                switch finished.terminationReason {
                case .uncaughtSignal:
                    "The supervisor was killed by signal \(finished.terminationStatus)."
                default:
                    "The supervisor exited with status \(finished.terminationStatus)."
                }
            DispatchQueue.main.async {
                MainActor.assumeIsolated { self?.finished(generation, description) }
            }
        }

        do {
            try child.run()
        } catch {
            stdout.fileHandleForReading.readabilityHandler = nil
            throw Failure(
                message: "Не удалось запустить службу C-lern.",
                detail: "\(launch.command.joined(separator: " ")): \(error.localizedDescription)")
        }
        process = child
        self.exitSignal = exitSignal
        input = stdin.fileHandleForWriting
        stopRequested = false
        pending = Data()
        outputClosed = false
        exited = nil
        AppLog.write("supervisor started, pid \(child.processIdentifier)")
    }

    /// Asks the supervisor to shut down: end of file on its standard input, then SIGTERM.
    /// It finishes on its own; this does not wait.
    func stop() {
        guard let process, !stopRequested else { return }
        stopRequested = true
        try? input?.close()
        input = nil
        if process.isRunning { process.terminate() }
        AppLog.write("asked the supervisor to stop")
    }

    /// For quitting: `stop()`, then wait for the exit, but no longer than `timeout`. It
    /// blocks the main thread on purpose: quitting may be asked for from a block on the main
    /// queue, which then cannot run the termination handler's report. True when it exited.
    @discardableResult
    func stopAndWait(upTo timeout: TimeInterval) -> Bool {
        guard isRunning, let exitSignal else { return true }
        stop()
        return exitSignal.wait(timeout: .now() + timeout) == .success
    }

    /// Calls `body` once the process has exited, or after `timeout` seconds, whichever
    /// comes first; at once when there is no process.
    func whenStopped(within timeout: Duration, _ body: @escaping () -> Void) {
        guard isRunning else {
            body()
            return
        }
        nextWaiter += 1
        let id = nextWaiter
        waiters[id] = body
        Task { [weak self] in
            try? await Task.sleep(for: timeout)
            self?.waiters.removeValue(forKey: id)?()
        }
    }

    /// Forgets the current process without waiting for it.
    private func abandon() {
        stop()
        process = nil
        runWaiters()
    }

    private func receive(_ chunk: Data, from generation: Int) {
        guard generation == self.generation else { return }
        if chunk.isEmpty {
            outputClosed = true
            if !pending.isEmpty { deliver(pending) }
            pending = Data()
            reportExitIfDone()
            return
        }
        pending.append(chunk)
        while let newline = pending.firstIndex(of: 0x0A) {
            let line = pending[pending.startIndex..<newline]
            deliver(Data(line))
            pending.removeSubrange(pending.startIndex...newline)
        }
        if pending.count > 1 << 20 {  // a line this long is not a status
            pending = Data()
        }
    }

    private func deliver(_ line: Data) {
        guard let status = SupervisorStatus(line: line) else { return }
        delegate?.supervisor(self, didReport: status)
    }

    private func finished(_ generation: Int, _ description: String) {
        guard generation == self.generation, process != nil else { return }
        process = nil
        input = nil
        let tail = stopRequested ? nil : log.flatMap { LogFile.tail(of: $0.url, after: $0.start) }
        exited = Exit(expected: stopRequested, description: description, logTail: tail)
        runWaiters()
        // The last status lines may still be on their way: give them a moment.
        if !outputClosed {
            Task { [weak self] in
                try? await Task.sleep(for: .milliseconds(300))
                guard generation == self?.generation else { return }
                self?.outputClosed = true
                self?.reportExitIfDone()
            }
        }
        reportExitIfDone()
    }

    private func reportExitIfDone() {
        guard outputClosed, let exit = exited else { return }
        exited = nil
        AppLog.write(exit.description + (exit.expected ? "" : " (unexpected)"))
        delegate?.supervisor(self, didExit: exit)
    }

    private func runWaiters() {
        let bodies = waiters.values
        waiters = [:]
        bodies.forEach { $0() }
    }
}

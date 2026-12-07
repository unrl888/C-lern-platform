import Foundation

/// The window's own log: one line per event, written to standard error and to `window.log`
/// in the logs directory. The supervisor keeps its own logs next to it.
@MainActor
enum AppLog {
    private static var file: FileHandle?
    private static var path: URL?
    private static let clock: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    /// Starts writing to `window.log` in `directory` as well; a log that cannot be opened is
    /// not an error worth stopping for.
    static func open(in directory: URL) {
        let url = directory.appendingPathComponent("window.log")
        guard url != path else { return }
        file = try? LogFile.openForAppending(url)
        path = url
    }

    static func write(_ message: String) {
        let line = Data("\(clock.string(from: Date())) \(message)\n".utf8)
        try? FileHandle.standardError.write(contentsOf: line)
        try? file?.write(contentsOf: line)
    }
}

/// Log files that only grow at the end, from any number of processes.
enum LogFile {
    /// A log larger than this is moved to `<name>.1` before it is opened again.
    static let rotationSize: UInt64 = 5 << 20

    static func openForAppending(_ url: URL) throws -> FileHandle {
        let manager = FileManager.default
        try manager.createDirectory(
            at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let size = (try? manager.attributesOfItem(atPath: url.path))?[.size] as? UInt64,
            size > rotationSize
        {
            let old = url.appendingPathExtension("1")
            try? manager.removeItem(at: old)
            try? manager.moveItem(at: url, to: old)
        }
        let descriptor = Darwin.open(url.path, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0o644)
        guard descriptor >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        return FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
    }

    /// The last `lines` lines written to the file after `offset`, or nil when there are none.
    static func tail(of url: URL, after offset: UInt64, lines: Int = 20) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        let end = (try? handle.seekToEnd()) ?? 0
        let start = max(offset, end > 16_384 ? end - 16_384 : 0)
        guard end > start, (try? handle.seek(toOffset: start)) != nil,
            let data = try? handle.readToEnd()
        else { return nil }
        let text = String(decoding: data, as: UTF8.self)
        let last = text.split(separator: "\n", omittingEmptySubsequences: true).suffix(lines)
        return last.isEmpty ? nil : last.joined(separator: "\n")
    }
}

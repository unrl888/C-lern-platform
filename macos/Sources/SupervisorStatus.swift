import Foundation

/// One status line of the supervisor: its whole state, the last line is the truth.
/// Mirrors `State` in `src/clern/desktop/state.py`; `macos/README.md` describes both.
struct SupervisorStatus: Equatable, Sendable {
    enum Phase: String, Sendable {
        case starting, running, stopping, stopped, failed
    }

    enum Sandbox: String, Sendable {
        case off, starting, ready, failed
    }

    var phase: Phase
    /// Where the pages are, from `running` on.
    var url: URL?
    /// Whether code can be checked.
    var sandbox: Sandbox
    /// For the learner, in Russian.
    var message: String?
    /// Technical, in English.
    var detail: String?

    /// Reads one line of the supervisor's standard output. Anything that is not a status
    /// object (a stray print, a phase from a newer supervisor) is nil and is skipped;
    /// unknown fields are ignored.
    init?(line: Data) {
        guard let object = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
            let phase = (object["phase"] as? String).flatMap(Phase.init(rawValue:))
        else { return nil }
        self.phase = phase
        url = (object["url"] as? String).flatMap(URL.init(string:)).flatMap { url in
            ["http", "https"].contains(url.scheme?.lowercased() ?? "") && url.host != nil
                ? url : nil
        }
        sandbox = (object["sandbox"] as? String).flatMap(Sandbox.init(rawValue:)) ?? .off
        message = Self.text(object["message"])
        detail = Self.text(object["detail"])
    }

    private static func text(_ value: Any?) -> String? {
        guard let text = value as? String else { return nil }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }
}

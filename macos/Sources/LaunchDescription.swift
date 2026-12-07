import Foundation

/// Something that went wrong, as the failure screen shows it.
struct Failure: Error {
    /// For the learner, in Russian.
    var message: String
    /// Technical, in English.
    var detail: String?
}

/// What to start: `launch.json` in the bundle's resources (written by `macos/build.sh`), or
/// the file named by `CLERN_APP_LAUNCH` during development.
struct LaunchDescription: Decodable {
    var command: [String]
    var directory: String?
    var environment: [String: String]?

    static let overrideVariable = "CLERN_APP_LAUNCH"

    static var defaultLogsDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/C-lern", isDirectory: true)
    }

    static func load() throws(Failure) -> LaunchDescription {
        let location: URL
        if let path = ProcessInfo.processInfo.environment[overrideVariable], !path.isEmpty {
            location = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
        } else if let bundled = Bundle.main.url(forResource: "launch", withExtension: "json") {
            location = bundled
        } else {
            throw Failure(
                message: "Не найдено описание запуска. Соберите приложение заново.",
                detail: "launch.json is missing from \(Bundle.main.resourcePath ?? "the bundle").")
        }
        let launch: LaunchDescription
        do {
            launch = try JSONDecoder().decode(
                LaunchDescription.self, from: Data(contentsOf: location))
        } catch {
            throw Failure(
                message: "Не удалось прочитать описание запуска. Соберите приложение заново.",
                detail: "\(location.path): \(error)")
        }
        guard launch.command.first?.isEmpty == false else {
            throw Failure(
                message: "В описании запуска нет команды. Соберите приложение заново.",
                detail: "\(location.path): \"command\" is empty.")
        }
        return launch
    }

    /// The child's whole environment: a few variables of the user's session, a UTF-8
    /// locale, and what the description adds. A GUI application has no shell `PATH`.
    var childEnvironment: [String: String] {
        let own = ProcessInfo.processInfo.environment
        var result = [
            "HOME": own["HOME"] ?? NSHomeDirectory(),
            "USER": own["USER"] ?? NSUserName(),
            "LOGNAME": own["LOGNAME"] ?? NSUserName(),
            "TMPDIR": own["TMPDIR"] ?? NSTemporaryDirectory(),
            "LANG": "en_US.UTF-8",
        ]
        result.merge(environment ?? [:]) { _, described in described }
        return result
    }

    /// Where the logs go: the supervisor's `CLERN_DESKTOP_LOGS` when the description sets it,
    /// so that the window and the supervisor always write to the same directory.
    var logsDirectory: URL {
        if let path = environment?["CLERN_DESKTOP_LOGS"], !path.isEmpty {
            return URL(fileURLWithPath: (path as NSString).expandingTildeInPath, isDirectory: true)
        }
        return Self.defaultLogsDirectory
    }

    var workingDirectory: URL? {
        directory.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath, isDirectory: true) }
    }

    /// The program to run: an absolute path, or a name looked up in the child's `PATH`.
    var executable: URL {
        let program = command[0]
        if program.contains("/") {
            return URL(fileURLWithPath: (program as NSString).expandingTildeInPath)
        }
        let path = childEnvironment["PATH"] ?? "/usr/bin:/bin"
        for directory in path.split(separator: ":") {
            let candidate = URL(fileURLWithPath: String(directory)).appendingPathComponent(program)
            if FileManager.default.isExecutableFile(atPath: candidate.path) {
                return candidate
            }
        }
        return URL(fileURLWithPath: program)
    }
}

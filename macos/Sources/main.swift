import AppKit

// The window of C-lern: starts the supervisor (`python -m clern.desktop run`), shows its
// launch and failure screens, and its pages in a web view once they are served.

let application = NSApplication.shared
let delegate = AppDelegate(selfTest: SelfTest.fromArguments(CommandLine.arguments))
application.delegate = delegate
application.run()

import AppKit
import XCTest

@MainActor
func waitForTestWindow(_ window: NSWindow, requireKey: Bool = false) async throws {
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.unhide(nil)
    window.makeKeyAndOrderFront(nil)
    app.activate(ignoringOtherApps: true)
    let clock = ContinuousClock()
    let deadline = clock.now + .seconds(5)
    var sawActiveHost = app.isActive
    repeat {
        if window.isKeyWindow || (!requireKey && window.isMainWindow) { return }
        try await Task.sleep(for: .milliseconds(50))
        sawActiveHost = sawActiveHost || app.isActive
    } while clock.now < deadline
    if window.isKeyWindow || (!requireKey && window.isMainWindow) { return }
    if !sawActiveHost && !window.isMainWindow {
        throw XCTSkip("Command-line XCTest host stayed inactive and could not make the test window key. Follow-up: app-hosted XCTest target (private Cognis #78).")
    }
    throw TestWindowActivationError(
        detail: "XCTest window did not become \(requireKey ? "key" : "key or main"): "
            + "active=\(app.isActive), key=\(window.isKeyWindow), main=\(window.isMainWindow)")
}

private struct TestWindowActivationError: LocalizedError {
    let detail: String
    var errorDescription: String? { detail }
}

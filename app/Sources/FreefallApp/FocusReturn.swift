import AppKit

/// Gives the keyboard back to the app the user came from.
/// `NSApplication.deactivate()` alone left Freefall in front after its command
/// box closed (seen on macOS 27: five seconds, until a click elsewhere), so
/// keys a Drive task typed went to Freefall. The app in front before is
/// brought forward instead, and Freefall hides if that did not work.
/// Main thread only, like the app delegate that drives it.
final class FocusReturn {
    nonisolated(unsafe) static let shared = FocusReturn()

    private var previous: NSRunningApplication?
    private var observer: NSObjectProtocol?
    /// How long the other app gets to come forward before Freefall hides.
    var fallbackDelay = 0.25
    var isActive: () -> Bool = { (NSApp as NSApplication?)?.isActive ?? false }
    var bringForward: (NSRunningApplication) -> Void = { app in
        (NSApp as NSApplication?)?.yieldActivation(to: app)
        app.activate(from: .current, options: [])
    }
    /// The overlays stay: their panels cannot be hidden (`canHide`).
    var hideApp: () -> Void = { (NSApp as NSApplication?)?.hide(nil) }

    /// Start remembering which app was in front (called at launch).
    func watch() {
        guard observer == nil else { return }
        note(NSWorkspace.shared.frontmostApplication)
        observer = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
        ) { [weak self] n in
            let app = n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            self?.note(app)
        }
    }

    func note(_ app: NSRunningApplication?) {
        // A process macOS has not registered as an app reports -1: nothing to go back to.
        guard let app, app.processIdentifier > 0,
              app.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return }
        previous = app
    }

    func giveBack() {
        guard isActive() else { return }
        generation += 1
        let asked = generation
        if let app = previous, !app.isTerminated { bringForward(app) }
        DispatchQueue.main.asyncAfter(deadline: .now() + fallbackDelay) { [weak self] in
            guard let self, self.generation == asked, self.isActive() else { return }
            self.hideApp()
        }
    }

    /// The user opened a Freefall window again: a pending hide must not close it.
    func cancel() { generation += 1 }
    private var generation = 0
}

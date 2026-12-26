import AppKit
import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class SilentCommandBoxMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    func start() throws {}
    func stop() {}
}

@MainActor
private func makeState(
    mode: InputMode = .drive,
    driveConsent: Bool = true,
    provider: String = "OpenAI",
    disclosureAccepted: Bool = true,
    permissions: InputReadiness.Permissions = .init(screenRecording: true, accessibility: true, microphone: .denied),
    connected: Bool = true
) -> (AppState, () -> Int, () -> Int, () -> Void) {
    let suite = "ai.freefall.app.command-box-hide-tests.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, mic: SilentCommandBoxMic())
    s.keyIsSaved = { _ in false }
    s.provider = provider
    s.model = BrainLaunch.provider(named: provider).defaultModel
    s.captureMode = .screen
    s.driveConsent = driveConsent
    s.mode = mode
    s.consent = disclosureAccepted
        ? Disclosure.Consent(accepted: Set(s.recipients(includeLive: true)))
        : Disclosure.Consent()
    s.startAudioWatch = { _ in {} }
    s.readPermissions = { permissions }
    s.recordReadiness = { _ in }
    s.ensureBrain = { _, _ in }
    var deactivations = 0
    // Freefall in front, over an app that comes forward when asked.
    var front = s.ownPID
    s.frontmostPID = { front }
    s.processIdentity = { ProcessIdentity(pid: $0, startSec: 1, startUsec: 0) }
    s.appActivated(4242)
    s.activateApp = { pid in
        deactivations += 1
        front = pid
        return true
    }
    s.sendAsk = { _, _, _ in }
    var hides = 0
    s.closeCommandBox = { hides += 1 }
    if connected {
        var cfg = SessionConfig()
        cfg.mode = mode
        s.session = ClientSession(config: cfg)
        s.status = .connected
    } else {
        s.status = .off
    }
    let cleanup = { store.removePersistentDomain(forName: suite) }
    return (s, { deactivations }, { hides }, cleanup)
}

@MainActor
private func makeDelegate() -> (AppDelegate, AppState, NSStatusItem, () -> Void) {
    _ = NSApplication.shared
    let (state, _, _, cleanState) = makeState(connected: false)
    let delegate = AppDelegate(state: state)
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    delegate.statusItem = item
    let cleanup = {
        delegate.dismissCommandBox()
        NSStatusBar.system.removeStatusItem(item)
        cleanState()
    }
    return (delegate, state, item, cleanup)
}

@MainActor @Test func driveSubmitHidesCommandBoxAndYieldsFocus() {
    let (s, deactivations, hides, cleanup) = makeState()
    defer { cleanup() }

    s.draft = "open Help menu"
    s.ask(s.draft)
    #expect(hides() == 1)
    #expect(deactivations() == 1)
    #expect(s.draft.isEmpty)
    #expect(s.pendingText.isEmpty)
}

@MainActor @Test func driveSubmitWhileDisconnectedOrConnectingHidesAndYieldsOnceConnecting() {
    let (disconnected, discDeact, discHides, clean1) = makeState(connected: false)
    defer { clean1() }
    disconnected.draft = "open Help menu"
    disconnected.ask(disconnected.draft)
    #expect(disconnected.status == .connecting)
    #expect(discHides() == 1)
    #expect(discDeact() == 1)
}

@MainActor @Test func nonDriveAndReplaySubmitsLeaveCommandBoxAndFocusAlone() {
    for mode in [InputMode.dryRun, .guide, .background] {
        let (s, deactivations, hides, cleanup) = makeState(mode: mode)
        defer { cleanup() }
        s.ask("open Help menu")
        #expect(hides() == 0)
        #expect(deactivations() == 0)
    }

    let (replayState, replayDeact, replayHides, cleanReplay) = makeState(mode: .drive)
    defer { cleanReplay() }
    replayState.ask("open Help menu", replay: true)
    #expect(replayHides() == 0)
    #expect(replayDeact() == 0)

    let (blocked, blockedDeact, blockedHides, cleanBlocked) = makeState(
        mode: .drive,
        permissions: .init(screenRecording: true, accessibility: false, microphone: .allowed)
    )
    defer { cleanBlocked() }
    blocked.ask("open Help menu")
    #expect(blockedHides() == 0)
    #expect(blockedDeact() == 0)
}

@MainActor @Test func activeDriveTaskHidesCommandBoxAndYieldsFocus() {
    let (s, deactivations, hides, cleanup) = makeState(mode: .drive)
    defer { cleanup() }

    s.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "open Calculator", notes: nil, origin: "user"))
    #expect(hides() == 1)
    #expect(deactivations() == 1)

    // Completed task does not hide or yield again.
    s.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "open Calculator", notes: nil, origin: "user"))
    #expect(hides() == 1)
    #expect(deactivations() == 1)

    let (bg, bgDeactivations, bgHides, cleanBg) = makeState(mode: .background)
    defer { cleanBg() }
    bg.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "open Calculator", notes: nil, origin: "user"))
    #expect(bgHides() == 0)
    #expect(bgDeactivations() == 0)
}

@MainActor @Test func answerReopensCommandBoxAfterActiveTaskEndsAndImmediatelyWhenIdle() {
    let (s, _, _, cleanup) = makeState(mode: .drive)
    defer { cleanup() }
    s.brainSession = "current-session"
    var reveals = 0
    s.revealCommandBox = { reveals += 1 }

    s.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "Toggle setting", notes: nil, origin: "user"))
    s.showAnswer("Which toggle?")
    #expect(reveals == 0)

    s.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "Toggle setting", notes: nil, origin: "user"))
    #expect(reveals == 1)

    s.showProblem("Something went wrong")
    #expect(reveals == 2)

    s.quietSessions = true
    s.showAnswer("Self test")
    #expect(reveals == 2)
}

@MainActor @Test func dismissCommandBoxTearsDownPanelAndDetachesPopoverWatch() throws {
    let (delegate, _, _, cleanup) = makeDelegate()
    defer { cleanup() }

    guard let screen = NSScreen.main ?? NSScreen.screens.first else { return }
    delegate.showCommandPanel(on: screen)
    let panel = try #require(delegate.commandPanel)
    #expect(panel.isVisible)

    let sentinel = NotificationCenter.default.addObserver(forName: NSWindow.didResizeNotification, object: nil, queue: .main) { _ in }
    delegate.popoverWatch = [sentinel]

    delegate.dismissCommandBox()
    #expect(!panel.isVisible)
    #expect(delegate.commandPanel == nil)
    #expect(delegate.popoverWatch.isEmpty)
    #expect(delegate.suppressPopoverPromotion)
}

@MainActor @Test func keepPopoverOnScreenDoesNotPromoteWhileClosingOrSuppressed() throws {
    let (delegate, _, item, cleanup) = makeDelegate()
    defer { cleanup() }

    let button = try #require(item.button)
    let vc = NSViewController()
    vc.view = NSView(frame: NSRect(x: 0, y: 0, width: 20_000, height: 20_000))
    delegate.popover.animates = false
    delegate.popover.contentViewController = vc
    delegate.popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
    defer { delegate.closePopoverProgrammatically(animated: false) }

    delegate.closingPopoverProgrammatically = true
    delegate.keepPopoverOnScreen()
    #expect(delegate.commandPanel == nil)
    delegate.closingPopoverProgrammatically = false

    delegate.suppressPopoverPromotion = true
    delegate.keepPopoverOnScreen()
    #expect(delegate.commandPanel == nil)

    delegate.popoverDidShow(Notification(name: NSPopover.didShowNotification, object: delegate.popover))
    #expect(delegate.commandPanel == nil)
    #expect(delegate.popoverWatch.isEmpty)
    #expect(!delegate.popover.isShown)
}

@MainActor @Test func closePopoverProgrammaticallyDetachesWatchBeforeClosing() {
    let (delegate, _, _, cleanup) = makeDelegate()
    defer { cleanup() }

    var notified = 0
    let probeWindow = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 100, height: 100),
                               styleMask: [.borderless], backing: .buffered, defer: false)
    let token = NotificationCenter.default.addObserver(forName: NSWindow.didResizeNotification, object: probeWindow, queue: nil) { _ in
        notified += 1
    }
    delegate.popoverWatch = [token]

    delegate.closePopoverProgrammatically(animated: false)
    #expect(delegate.popoverWatch.isEmpty)

    NotificationCenter.default.post(name: NSWindow.didResizeNotification, object: probeWindow)
    #expect(notified == 0)
}

import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

/// Submitting a live Drive-mode task from the command box yields app focus back
/// to the app underneath so global HID keystrokes do not land on Freefall.
/// Non-Drive modes, replays, and blocked submits leave focus alone.
private final class SilentMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    func start() throws {}
    func stop() {}
}

@MainActor
private func makeAskState(
    mode: InputMode = .drive,
    driveConsent: Bool = true,
    provider: String = "OpenAI",
    disclosureAccepted: Bool = true,
    permissions: InputReadiness.Permissions = .init(screenRecording: true, accessibility: true, microphone: .denied),
    connected: Bool = true
) -> (AppState, () -> Int) {
    let suite = "ai.freefall.app.ask-focus-tests.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, mic: SilentMic())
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
    s.deactivateApp = { deactivations += 1 }
    var hides = 0
    s.hideCommandBox = { hides += 1 }
    if connected {
        s.session = ClientSession(config: SessionConfig())
        s.status = .connected
    } else {
        s.status = .off
    }
    return (s, { deactivations })
}

@MainActor @Test func driveSubmitWhenConnectedYieldsFocus() {
    let (s, deactivations) = makeAskState()
    s.draft = "open Help menu"
    s.ask(s.draft)
    #expect(deactivations() == 1)
    #expect(s.draft.isEmpty)
    #expect(s.pendingText.isEmpty)
}

@MainActor @Test func driveSubmitWhenConnectingYieldsFocusAndQueues() {
    let (s, deactivations) = makeAskState(connected: false)
    s.status = .connecting
    s.draft = "open Help menu"
    s.ask(s.draft)
    #expect(deactivations() == 1)
    #expect(s.draft.isEmpty)
    #expect(s.pendingText.map(\.text) == ["open Help menu"])
}

@MainActor @Test func driveSubmitWhenDisconnectedYieldsFocusOnceConnectStarts() {
    let (s, deactivations) = makeAskState(connected: false)
    s.draft = "open Help menu"
    s.ask(s.draft)
    #expect(s.status == .connecting)
    #expect(deactivations() == 1)
    #expect(s.pendingText.map(\.text) == ["open Help menu"])
}

@MainActor @Test func driveSubmitDoesNotYieldWhenConnectFailsImmediately() {
    let (s, deactivations) = makeAskState(connected: false)
    s.brainURL = "not a valid url"
    s.ask("open Help menu")
    #expect(deactivations() == 0)
    #expect(s.pendingText.isEmpty)
}

@MainActor @Test func driveReplayDoesNotYieldFocus() {
    let (s, deactivations) = makeAskState()
    s.ask("open Help menu", replay: true)
    #expect(deactivations() == 0)
}

@MainActor @Test func nonDriveModesDoNotYieldFocus() {
    for mode in [InputMode.dryRun, .guide, .background] {
        let (s, deactivations) = makeAskState(mode: mode)
        s.ask("open Help menu")
        #expect(deactivations() == 0, "mode \(mode.rawValue) should not yield focus")
    }

    let (noConsent, noConsentCount) = makeAskState(mode: .drive, driveConsent: false)
    noConsent.ask("open Help menu")
    #expect(noConsentCount() == 0)

    let (demo, demoCount) = makeAskState(mode: .drive, provider: "Demo")
    demo.ask("open Help menu")
    #expect(demoCount() == 0)

    let (forced, forcedCount) = makeAskState(mode: .drive)
    forced.forcedMode = .dryRun
    forced.ask("open Help menu")
    #expect(forcedCount() == 0)
}

@MainActor @Test func emptyAndWhitespaceSubmitDoesNotYieldFocus() {
    let (s, deactivations) = makeAskState()
    s.ask("")
    s.ask("   \n\t  ")
    #expect(deactivations() == 0)
}

@MainActor @Test func readinessBlockedSubmitDoesNotYieldFocus() {
    for perms in [
        InputReadiness.Permissions(screenRecording: false, accessibility: true, microphone: .allowed),
        InputReadiness.Permissions(screenRecording: true, accessibility: false, microphone: .allowed),
    ] {
        let (s, deactivations) = makeAskState(permissions: perms)
        s.draft = "open Help menu"
        s.ask(s.draft)
        #expect(deactivations() == 0)
        #expect(s.draft == "open Help menu")
    }
}

@MainActor @Test func disclosureBlockedSubmitDoesNotYieldFocus() {
    let (s, deactivations) = makeAskState(disclosureAccepted: false)
    var showedDisclosure = 0
    s.showDisclosure = { showedDisclosure += 1 }
    s.ask("open Help menu")
    #expect(deactivations() == 0)
    #expect(showedDisclosure == 1)
    #expect(s.needsDisclosure)
}

@MainActor @Test func driveTasksHideCommandBoxAndNonDriveModesKeepItVisible() {
    let (s, _) = makeAskState(mode: .drive)
    var hides = 0
    s.hideCommandBox = { hides += 1 }
    s.ask("open Calculator")
    #expect(hides == 1)

    // Active task callback in Drive mode also hides the floating command box.
    s.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "open Calculator", notes: nil, origin: "user"))
    #expect(hides == 2)
    // Completed task does not hide it again.
    s.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "open Calculator", notes: nil, origin: "user"))
    #expect(hides == 2)

    // Non-Drive modes leave the command box open.
    let (bg, _) = makeAskState(mode: .background)
    var bgHides = 0
    bg.hideCommandBox = { bgHides += 1 }
    bg.ask("open Calculator")
    bg.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "open Calculator", notes: nil, origin: "user"))
    #expect(bgHides == 0)
}

@MainActor @Test func answerReopensCommandBoxAfterTaskEndsAndImmediatelyWhenIdle() {
    let (s, _) = makeAskState(mode: .drive)
    s.brainSession = "current-session"
    // A stale "active" task from a prior crashed session must not block reopening.
    s.tasks.insert(
        TaskRecord(id: "stale", run: "earlier-session/99", title: "Interrupted run", state: "active", started: Date(), ended: nil, mode: "drive", notes: []),
        at: 0
    )
    var reveals = 0
    s.revealCommandBox = { reveals += 1 }

    // While a task is active in this session, an answer defers reopening so it won't block clicks.
    s.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "Switch account", notes: nil, origin: "user"))
    s.showAnswer("Should I add another account?")
    #expect(reveals == 0)

    // Once the task finishes, the command box pops back open with the question.
    s.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "Switch account", notes: nil, origin: "user"))
    #expect(reveals == 1)

    // When idle (even with a stale history entry), an answer or problem reopens immediately.
    s.showProblem("Something went wrong")
    #expect(reveals == 2)

    // Quiet self-test sessions never reopen the command box.
    s.quietSessions = true
    s.showAnswer("Self test")
    #expect(reveals == 2)
}

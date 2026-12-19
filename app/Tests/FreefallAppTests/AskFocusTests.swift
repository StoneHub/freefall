import Foundation
import FreefallClient
@testable import FreefallCore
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
    s.appIsActive = { true }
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
    #expect(s.pendingFocusYield)
}

@MainActor @Test func disclosureDeferredDriveSubmitYieldsOnceAfterConsentAndConnect() {
    let (s, deactivations) = makeAskState(disclosureAccepted: false, connected: false)
    var showedDisclosure = 0
    s.showDisclosure = { showedDisclosure += 1 }
    s.ask("open Help menu")
    #expect(showedDisclosure == 1)
    #expect(deactivations() == 0)
    #expect(s.pendingFocusYield)
    #expect(s.pendingText.map(\.text) == ["open Help menu"])

    // A connected event before consent keeps both the request and deferred yield.
    let early = ClientSession(config: SessionConfig())
    s.wire(early)
    s.session = early
    early.events.connected(SessionCreated(session: "early"))
    #expect(deactivations() == 0)
    #expect(s.pendingFocusYield)
    #expect(s.pendingText.map(\.text) == ["open Help menu"])

    s.acceptDisclosure()
    let session = ClientSession(config: SessionConfig())
    s.wire(session)
    s.session = session
    session.events.connected(SessionCreated(session: "offline"))
    #expect(s.status == .connected)
    #expect(s.effectiveMode == .drive)
    #expect(s.pendingText.isEmpty)
    #expect(!s.pendingFocusYield)
    #expect(deactivations() == 1)

    // A later reconnect does not yield a second time.
    session.events.connected(SessionCreated(session: "offline-2"))
    #expect(deactivations() == 1)
}

@MainActor @Test func disclosureDeferredDriveSubmitDoesNotYieldIfModeChangedOrFocusLostOrStopped() {
    // Switched away from Drive before connect drains.
    let (modeChanged, modeDeactivations) = makeAskState(disclosureAccepted: false, connected: false)
    modeChanged.ask("open Help menu")
    modeChanged.mode = .dryRun
    modeChanged.acceptDisclosure()
    let modeSession = ClientSession(config: SessionConfig())
    modeChanged.wire(modeSession)
    modeChanged.session = modeSession
    modeSession.events.connected(SessionCreated(session: "offline"))
    #expect(modeChanged.pendingText.isEmpty)
    #expect(!modeChanged.pendingFocusYield)
    #expect(modeDeactivations() == 0)

    // Freefall no longer owns focus before connect drains.
    let (inactive, inactiveDeactivations) = makeAskState(disclosureAccepted: false, connected: false)
    inactive.ask("open Help menu")
    inactive.appIsActive = { false }
    inactive.acceptDisclosure()
    let inactiveSession = ClientSession(config: SessionConfig())
    inactive.wire(inactiveSession)
    inactive.session = inactiveSession
    inactiveSession.events.connected(SessionCreated(session: "offline"))
    #expect(inactive.pendingText.isEmpty)
    #expect(!inactive.pendingFocusYield)
    #expect(inactiveDeactivations() == 0)

    // Stopped before accepting disclosure clears the deferred yield.
    let (stopped, stoppedDeactivations) = makeAskState(disclosureAccepted: false, connected: false)
    stopped.ask("open Help menu")
    #expect(stopped.pendingFocusYield)
    stopped.stop()
    #expect(stopped.pendingText.isEmpty)
    #expect(!stopped.pendingFocusYield)
    stopped.acceptDisclosure()
    let stoppedSession = ClientSession(config: SessionConfig())
    stopped.wire(stoppedSession)
    stopped.session = stoppedSession
    stoppedSession.events.connected(SessionCreated(session: "offline"))
    #expect(stoppedDeactivations() == 0)
}

@MainActor @Test func connectingDriveSubmitAfterConsentDoesNotYieldTwice() {
    let (s, deactivations) = makeAskState(disclosureAccepted: true, connected: false)
    s.ask("open Help menu")
    #expect(deactivations() == 1)
    #expect(!s.pendingFocusYield)

    let session = ClientSession(config: SessionConfig())
    s.wire(session)
    s.session = session
    session.events.connected(SessionCreated(session: "offline"))
    #expect(deactivations() == 1)
}

@MainActor @Test func disclosureDeferredReplayDoesNotYieldAfterConsent() {
    let (s, deactivations) = makeAskState(disclosureAccepted: false, connected: false)
    s.ask("open Help menu", replay: true)
    #expect(!s.pendingFocusYield)
    s.acceptDisclosure()
    let session = ClientSession(config: SessionConfig())
    s.wire(session)
    s.session = session
    session.events.connected(SessionCreated(session: "offline"))
    #expect(deactivations() == 0)
}

@MainActor @Test func brainReportedDisclosureAfterDriveSubmitYieldsAgainAfterConsent() {
    let (s, deactivations) = makeAskState(provider: "Local", disclosureAccepted: true, connected: false)
    var showedDisclosure = 0
    s.showDisclosure = { showedDisclosure += 1 }
    s.ask("open Help menu")
    #expect(deactivations() == 1)
    #expect(!s.pendingFocusYield)

    // First connection reports an unaccepted recipient; showing disclosure
    // re-activates Freefall while the request stays queued.
    let first = ClientSession(config: SessionConfig())
    s.wire(first)
    s.session = first
    first.events.connected(SessionCreated(
        session: "s-extra", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(showedDisclosure == 1)
    #expect(!s.disclosureAccepted)
    #expect(s.needsDisclosure)
    #expect(s.pendingFocusYield)
    #expect(s.pendingText.map(\.text) == ["open Help menu"])
    #expect(deactivations() == 1)

    // After consent, the next connection checks appIsActive() and yields again.
    s.acceptDisclosure()
    let second = ClientSession(config: SessionConfig())
    s.wire(second)
    s.session = second
    second.events.connected(SessionCreated(
        session: "s-extra-2", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(s.pendingText.isEmpty)
    #expect(!s.pendingFocusYield)
    #expect(deactivations() == 2)
}

@MainActor @Test func brainReportedDisclosureDoesNotYieldWhenInactiveOrReplayOnly() {
    let (inactive, inactiveCount) = makeAskState(provider: "Local", disclosureAccepted: true, connected: false)
    inactive.ask("open Help menu")
    #expect(inactiveCount() == 1)
    let first = ClientSession(config: SessionConfig())
    inactive.wire(first)
    inactive.session = first
    first.events.connected(SessionCreated(
        session: "s-extra", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(inactive.pendingFocusYield)
    inactive.appIsActive = { false }
    inactive.acceptDisclosure()
    let second = ClientSession(config: SessionConfig())
    inactive.wire(second)
    inactive.session = second
    second.events.connected(SessionCreated(
        session: "s-extra-2", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(inactive.pendingText.isEmpty)
    #expect(!inactive.pendingFocusYield)
    #expect(inactiveCount() == 1)

    // Replay-only request never arms pendingFocusYield on a brain-reported disclosure.
    let (replay, replayCount) = makeAskState(provider: "Local", disclosureAccepted: true, connected: false)
    replay.ask("open Help menu", replay: true)
    let rs = ClientSession(config: SessionConfig())
    replay.wire(rs)
    replay.session = rs
    rs.events.connected(SessionCreated(
        session: "s-extra", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(!replay.pendingFocusYield)
    #expect(replayCount() == 0)

    // Stop after the second disclosure clears the queued request and deferred yield.
    let (stopped, stoppedCount) = makeAskState(provider: "Local", disclosureAccepted: true, connected: false)
    stopped.ask("open Help menu")
    #expect(stoppedCount() == 1)
    let ss = ClientSession(config: SessionConfig())
    stopped.wire(ss)
    stopped.session = ss
    ss.events.connected(SessionCreated(
        session: "s-extra", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(stopped.pendingFocusYield)
    stopped.stop()
    #expect(stopped.pendingText.isEmpty)
    #expect(!stopped.pendingFocusYield)
    stopped.acceptDisclosure()
    let ss2 = ClientSession(config: SessionConfig())
    stopped.wire(ss2)
    stopped.session = ss2
    ss2.events.connected(SessionCreated(
        session: "s-extra-2", provider: "ollama:qwen2.5vl:7b", decider: "openai:gpt-6-luna",
        stt: "openai:gpt-4o-mini-transcribe", voice_local: false))
    #expect(stoppedCount() == 1)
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

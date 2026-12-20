import Foundation
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class StubMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    func start() throws {}
    func stop() {}
}

@MainActor
private func makeAppState(connected: Bool = true) -> AppState {
    let suite = "ai.freefall.app.stuck-overlay-tests.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, mic: StubMic())
    s.keyIsSaved = { _ in true }
    s.provider = "Anthropic"
    s.model = BrainLaunch.provider(named: "Anthropic").defaultModel
    s.captureMode = .screen
    s.driveConsent = true
    s.mode = .drive
    s.consent = Disclosure.Consent(accepted: Set(s.recipients(includeLive: true)))
    s.startAudioWatch = { _ in {} }
    s.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
    s.recordReadiness = { _ in }
    s.saveHistory = { _, _ in }
    s.ensureBrain = { _, _ in }
    s.deactivateApp = {}
    s.hideCommandBox = {}
    s.revealCommandBox = {}
    s.tasks = []
    if connected {
        s.session = ClientSession(config: SessionConfig())
        s.brainSession = "s_test"
        s.status = .connected
    } else {
        s.status = .off
    }
    return s
}

@MainActor @Suite struct StuckOverlayTests {
    @Test func stoppedTaskResetsStuckThinkingWaitingConfirmAndStreamingBubble() {
        let state = makeAppState()
        var now = 200.0
        state.overlay.model.clock = { now }
        var confirmReplies: [(String, Bool)] = []
        state.overlay.model.onConfirm = { confirmReplies.append(($0, $1)) }

        // Start a Drive task, then simulate stuck .waiting + confirm + streaming transcript.
        state.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "Draw me a picture of a blue whale", notes: nil, origin: "user"))
        state.label = .waiting
        state.overlay.model.requestConfirm(id: "c1", summary: "Click OK", countdown: 10)
        state.overlay.model.streamBubble("Draw me a picture of a blue whale", style: .transcript, final: false)

        // Task stops with user-input interruption.
        state.taskUpdated(TaskUpdated(taskID: "2", state: "stopped", title: "Draw me a picture of a blue whale",
                                      notes: ["Stopped: interrupted by user input"], origin: "user"))

        #expect(state.overlay.model.state == .idle)
        #expect(state.overlay.model.labelText.isEmpty)
        #expect(state.overlay.model.confirm == nil)
        #expect(confirmReplies.count == 1 && confirmReplies[0] == ("c1", false))
        #expect(state.overlay.model.bubble?.streaming == false)
        #expect(state.label == .idle)
        #expect(state.current == nil)

        // Transcript bubble expires after its hold window.
        now = 206.0
        state.overlay.model.advance(pointer: .zero, now: now)
        #expect(state.overlay.model.bubble == nil)
    }

    @Test func doneTaskResetsStuckThinkingToListeningWhenLiveAndIdleOtherwise() {
        let state = makeAppState()
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "Draw a sunset", notes: nil, origin: "user"))
        state.label = .thinking
        state.overlay.model.set(state: .thinking)

        state.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "Draw a sunset", notes: ["Done"], origin: "user"))
        #expect(state.overlay.model.state == .idle)
        #expect(state.label == .idle)

        // While Live is on, finishing a task returns to .listening.
        state.live = true
        state.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "Draw a whale", notes: nil, origin: "user"))
        state.label = .working
        state.overlay.model.set(state: .working)

        state.taskUpdated(TaskUpdated(taskID: "2", state: "stopped", title: "Draw a whale",
                                      notes: ["Stopped: interrupted by user input"], origin: "user"))
        #expect(state.overlay.model.state == .listening)
        #expect(state.label == .listening)
    }

    @Test func pausedOverlayAfterInterruptionAutoResetsAndSyncsAppStateLabel() {
        let state = makeAppState()
        var now = 300.0
        state.overlay.model.clock = { now }

        state.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "Draw me a picture of a blue whale", notes: nil, origin: "user"))
        // Brain sends Paused right before task.updated(stopped) on input.nack.
        state.label = .paused
        state.overlay.model.setLabel("Paused")
        state.taskUpdated(TaskUpdated(taskID: "2", state: "stopped", title: "Draw me a picture of a blue whale",
                                      notes: ["Stopped: interrupted by user input"], origin: "user"))

        // Paused shows briefly, then resets cleanly to idle on both overlay and AppState.label.
        #expect(state.overlay.model.state == .paused)
        now = 304.5
        state.overlay.model.advance(pointer: .zero, now: now)
        #expect(state.overlay.model.state == .idle && state.overlay.model.labelText.isEmpty)
        #expect(state.label == .idle)

        // Explicit stop() dismisses a Paused pill right away even if brain already sent Paused.
        now = 310.0
        state.label = .paused
        state.overlay.model.setLabel("Paused")
        state.stop()
        #expect(state.overlay.model.state == .idle && state.overlay.model.labelText.isEmpty)
        #expect(state.label == .idle)
    }

    @Test func staleActiveTaskFromEarlierSessionNeverSticksAsCurrentNowCard() {
        let state = makeAppState()
        state.brainSession = "s_current"
        state.tasks = [
            TaskRecord(id: "stale", run: "earlier-session/99", title: "Interrupted run", state: "active",
                       started: Date(), ended: nil, mode: "drive", notes: []),
        ]
        #expect(state.current == nil, "stale active run from an earlier session must not stick in Now")

        // Even before connecting (brainSession == nil), a record from an earlier run is not current.
        state.brainSession = nil
        #expect(state.current == nil)

        // An active task for the current session does appear in current, then clears when stopped.
        state.brainSession = "s_current"
        state.taskUpdated(TaskUpdated(taskID: "3", state: "active", title: "Draw whale", notes: nil, origin: "user"))
        #expect(state.current?.title == "Draw whale")
        state.taskUpdated(TaskUpdated(taskID: "3", state: "stopped", title: "Draw whale",
                                      notes: ["Stopped: interrupted by user input"], origin: "user"))
        #expect(state.current == nil)
    }

    @Test func stopListeningWhileDisconnectedAndAnswerDismissDoNotLeaveStuckUI() {
        let state = makeAppState(connected: false)
        state.listening = true
        state.overlay.model.set(state: .listening)

        state.stopListening()
        #expect(!state.listening)
        #expect(state.overlay.model.state == .idle && state.overlay.model.labelText.isEmpty)

        state.showProblem("Something went wrong")
        state.answerNote = "Copied"
        state.pendingRevealForAnswer = true
        state.dismissAnswer()
        #expect(state.answer == nil)
        #expect(state.answerNote == nil)
        #expect(!state.answerIsProblem)
        #expect(!state.pendingRevealForAnswer)
    }
}

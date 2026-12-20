import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// All offline: `startCapturer` and `restoreAccessibility` are stubbed so
/// `SCShareableContent` and real apps are never touched.
@MainActor
@Suite struct OnDemandCaptureTests {
    final class Spy {
        var starts: [ScreenCapturer] = []
        var restores = 0
        var sent: [Envelope] = []
    }

    func makeSession(onDemand: Bool = true, grace: Double = 0.06, overlay: OverlayController? = nil,
                     captureEnabled: Bool = true, blankFrames: Bool = false) -> (ClientSession, Spy) {
        var cfg = SessionConfig()
        cfg.mode = .dryRun
        cfg.captureEnabled = captureEnabled
        cfg.onDemandCapture = onDemand
        cfg.idleCaptureGraceSeconds = grace
        cfg.blankFrames = blankFrames
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: overlay)
        let spy = Spy()
        s.startCapturer = { spy.starts.append($0) }
        s.restoreAccessibility = { spy.restores += 1 }
        s.connection.sentTap = { spy.sent.append($0) }
        return (s, spy)
    }

    func connect(_ s: ClientSession) {
        s.handle(Envelope(type: EventType.sessionCreated, ts: 0,
                          data: ["session": "s_test", "brain": "freefall/0.2", "provider": "fake:demo"]))
    }

    func wait(_ seconds: Double) async throws {
        try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
    }

    @Test func defaultsEnableOnDemandCaptureAndGracePeriod() {
        let cfg = SessionConfig()
        #expect(cfg.captureEnabled)
        #expect(cfg.onDemandCapture)
        #expect(cfg.idleCaptureGraceSeconds == 3.0)
    }

    @Test func idleConnectedSessionDoesNotStartCapturer() async throws {
        let (s, spy) = makeSession()
        defer { s.close() }
        connect(s)
        try await wait(0.05)
        #expect(s.capturer == nil)
        #expect(!s.capturing)
        #expect(spy.starts.isEmpty)
        #expect(spy.restores == 0)
    }

    @Test func optingOutStartsCaptureImmediatelyAndKeepsItRunning() async throws {
        let (s, spy) = makeSession(onDemand: false, grace: 0.03)
        defer { s.close() }
        connect(s)
        try await wait(0.08)
        #expect(s.capturer != nil)
        #expect(s.capturing)
        #expect(spy.starts.count == 1)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Listening"]))
        try await wait(0.08)
        #expect(s.capturer != nil)
        #expect(s.capturing)
    }

    @Test func blankFramesSelfTestModeUnaffected() {
        let (s, spy) = makeSession(onDemand: true, captureEnabled: false, blankFrames: true)
        defer { s.close() }
        connect(s)
        #expect(s.capturer == nil)
        #expect(s.blankTimer != nil)
        #expect(spy.starts.isEmpty)
    }

    @Test func typedAskStartsCaptureAndIdleGraceTearsItDown() async throws {
        let (s, spy) = makeSession(grace: 0.06)
        defer { s.close() }
        connect(s)
        #expect(s.capturer == nil)

        s.sendText("click submit")
        try await wait(0.02)
        let first = try #require(s.capturer)
        #expect(s.capturing && !first.stopped)
        #expect(spy.starts.count == 1)

        // Brain starts task and then finishes it.
        s.handle(Envelope(type: EventType.taskUpdated, ts: 1,
                          data: ["task_id": "1", "state": "active", "title": "click submit"]))
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Thinking"]))
        try await wait(0.1)
        // Still active: capture must stay running.
        #expect(s.capturer === first && !first.stopped)

        s.handle(Envelope(type: EventType.taskUpdated, ts: 2,
                          data: ["task_id": "1", "state": "done", "title": "click submit"]))
        s.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Listening"]))
        // Still within grace period right after finishing.
        #expect(s.capturer === first)
        #expect(s.idleCaptureTimer != nil)

        try await wait(0.15)
        #expect(s.capturer == nil)
        #expect(!s.capturing)
        #expect(first.stopped)
        #expect(spy.restores == 1)
    }

    @Test func activityDuringGracePeriodCancelsIdleStopWithoutRestarting() async throws {
        let (s, spy) = makeSession(grace: 0.12)
        defer { s.close() }
        connect(s)

        s.sendText("first task")
        let first = try #require(s.capturer)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Listening"]))
        #expect(s.idleCaptureTimer != nil)

        // New activity arrives before grace expires.
        try await wait(0.04)
        s.sendText("follow-up")
        #expect(s.idleCaptureTimer == nil)
        try await wait(0.15)
        #expect(s.capturer === first)
        #expect(!first.stopped)
        #expect(spy.starts.count == 1)
        #expect(spy.restores == 0)
    }

    @Test func pushToTalkStartsCaptureAndStopsAfterErrorOrCompletion() async throws {
        let (s, spy) = makeSession(grace: 0.05)
        defer { s.close() }
        connect(s)
        #expect(s.capturer == nil)

        s.beginTalk()
        let c = try #require(s.capturer)
        #expect(s.talking && s.capturing)
        try await wait(0.1)
        #expect(s.capturer === c)

        // Releasing talk waits for STT result before going idle.
        s.endAudio()
        #expect(!s.talking && s.awaitingSpeechResult)
        try await wait(0.1)
        #expect(s.capturer === c && !c.stopped)

        // Brain says "No speech heard" -> idle grace tears down capture.
        s.handle(Envelope(type: EventType.error, ts: 2, data: ["code": "audio", "message": "No speech heard"]))
        #expect(!s.awaitingSpeechResult)
        try await wait(0.12)
        #expect(s.capturer == nil && c.stopped && spy.starts.count == 1 && spy.restores == 1)
    }

    @Test func liveModeKeepsCaptureRunningUntilLiveTurnsOff() async throws {
        let (s, spy) = makeSession(grace: 0.05)
        defer { s.close() }
        connect(s)
        #expect(s.capturer == nil)

        s.startLive(provider: "fake-live")
        let c = try #require(s.capturer)
        #expect(s.liveStarting)
        try await wait(0.1)
        #expect(s.capturer === c && !c.stopped)

        s.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": "fake-live"]))
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Listening"]))
        try await wait(0.12)
        #expect(s.capturer === c && !c.stopped)
        #expect(spy.starts.count == 1)

        s.stopLive()
        s.handle(Envelope(type: EventType.liveState, ts: 2, data: ["on": false, "provider": "fake-live"]))
        try await wait(0.12)
        #expect(s.capturer == nil && c.stopped && spy.restores == 1)
    }

    @Test func queuedTaskAndCommandsAndServerWakeStartAndReleaseCapture() async throws {
        let (s, spy) = makeSession(grace: 0.05)
        defer { s.close() }
        connect(s)

        // 1. Server wake for observe/decide via labelUpdated("Thinking").
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Thinking"]))
        let first = try #require(s.capturer)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Listening"]))
        try await wait(0.12)
        #expect(s.capturer == nil && first.stopped)

        // 2. Queued task wakes capture and holds it until done.
        s.handle(Envelope(type: EventType.taskUpdated, ts: 3,
                          data: ["task_id": "9", "state": "queued", "title": "later"]))
        let second = try #require(s.capturer)
        try await wait(0.1)
        #expect(s.capturer === second && !second.stopped)
        s.handle(Envelope(type: EventType.taskUpdated, ts: 4,
                          data: ["task_id": "9", "state": "done", "title": "later"]))
        try await wait(0.12)
        #expect(s.capturer == nil && second.stopped)

        // 3. Direct computer.commands wakes capture while executing, then stops.
        s.handle(Envelope(type: EventType.commands, ts: 5,
                          data: ["cmds": [["cmd_id": "c1", "line": "wait 10", "mode": "dry-run"]]]))
        let third = try #require(s.capturer)
        try await wait(0.15)
        #expect(s.capturer == nil && third.stopped)
        #expect(spy.starts.count == 3)
    }

    @Test func pendingConfirmationHoldsCaptureUntilAnswered() async throws {
        let overlay = OverlayController()
        let (s, _) = makeSession(grace: 0.05, overlay: overlay)
        defer { s.close() }
        connect(s)

        s.handle(Envelope(type: EventType.confirmRequest, ts: 1,
                          data: ["confirm_id": "cf_1", "cmd_id": "c1", "summary": "Send email", "countdown_s": 10]))
        let c = try #require(s.capturer)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Waiting for you"]))
        try await wait(0.12)
        #expect(s.capturer === c && !c.stopped && s.hasPendingConfirm)

        s.answerConfirm(id: "cf_1", approved: false)
        #expect(!s.hasPendingConfirm)
        try await wait(0.12)
        #expect(s.capturer == nil && c.stopped)
    }

    @Test func restartAfterIdlePreservesMonotonicFrameSequence() async throws {
        let (s, _) = makeSession(grace: 0.04)
        defer { s.close() }
        connect(s)

        s.sendText("task one")
        let first = try #require(s.capturer)
        s.lastFrameSeq = 42
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Listening"]))
        try await wait(0.1)
        #expect(s.capturer == nil && first.stopped)

        s.sendText("task two")
        let second = try #require(s.capturer)
        #expect(second !== first)
        #expect(second.seq == 42)
    }

    /// A restart the system's stop asked for must not outlive the need for it.
    @Test func goingIdleDropsAWaitingCaptureRestart() async throws {
        let (s, spy) = makeSession(grace: 0.04)
        defer { s.close() }
        connect(s)
        s.sendText("task")
        let c = try #require(s.capturer)
        s.captureStopped(c)
        #expect(s.captureRestart != nil && s.captureRestarts == 1)

        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Listening"]))
        try await wait(0.15)
        #expect(s.captureRestart == nil && s.captureRestarts == 0)
        #expect(s.capturer == nil && spy.starts.count == 1)
    }

    /// The user stopped sharing: a new ask must not start capture again.
    @Test func aNewAskDoesNotShareAgainAfterTheUserStoppedSharing() async throws {
        let (s, spy) = makeSession(grace: 0.04)
        defer { s.close() }
        connect(s)
        s.sendText("task")
        let c = try #require(s.capturer)
        s.captureStopped(c, error: CaptureRestartTests.userStopped)
        #expect(s.sharingStoppedByUser && c.stopped)

        s.sendText("another task")
        s.beginTalk()
        try await wait(0.05)
        #expect(spy.starts.count == 1)
    }
}

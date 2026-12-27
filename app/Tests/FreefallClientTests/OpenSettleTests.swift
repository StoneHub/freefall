import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Drive's `open` answers once the opened window has the keyboard and a
/// picture of it is out, so the key check of the next turn compares with that
/// window, not with the app used before. No app is opened and nothing is
/// posted here: opening, focus reads and the picture are seams.
@Suite struct OpenSettleTests {
    // Only compared, never read or acted on.
    static let before = AXContainer(AXUIElementCreateApplication(90_011))
    static let window = AXContainer(AXUIElementCreateApplication(90_012))
    static let dialog = AXContainer(AXUIElementCreateApplication(90_013))

    final class Log: @unchecked Sendable {
        var reads: [AXContainer?]  // what each focus read finds; the last one stays
        var taken = 0
        var pictures = 0
        var readsAtPicture = 0
        var outcomes: [ExecOutcome] = []
        init(_ reads: [AXContainer?]) { self.reads = reads }
        func next() -> AXContainer? {
            defer { taken += 1 }
            return reads[min(taken, reads.count - 1)]
        }
    }

    @MainActor func session(_ reads: [AXContainer?], mode: InputMode = .drive) -> (ClientSession, Log) {
        var config = SessionConfig()
        config.mode = mode
        config.driveConsent = true
        config.inputTap = false
        let s = ClientSession(config: config), log = Log(reads)
        s.executor.resolveOpen = { _ in .app(path: "/Applications/Notes.app") }
        s.executor.performOpen = { _, _ in nil }
        s.executor.runningPID = { _ in 4242 }
        s.executor.frontmostPID = { 4242 }
        s.axTrusted = { true }
        s.readMenuSnapshot = { _ in nil }
        s.readFocus = { _ in AXSearch.FocusRead(element: nil, container: log.next()) }
        s.events.commandDone = { _, out in log.outcomes.append(out) }
        s.sendPicture = { [weak s] done in
            log.pictures += 1
            log.readsAtPicture = log.taken
            if let s { s.history.record(seq: 8, ts: s.clock.now(), changedRect: nil) }
            done()
        }
        // The model saw the app used before on frame 7, and focus was there.
        s.focusGuard.record(Self.before, at: s.clock.now())
        s.focusGuard.record(Self.before, at: s.clock.now())
        s.history.record(seq: 7, ts: s.clock.now(), changedRect: nil)
        return (s, log)
    }

    @MainActor func open(_ s: ClientSession, _ log: Log, mode: String = "drive", limit: Double = 10) async {
        s.queue = [WireCommand(cmdID: "c_1", line: "open \"Notes\"", frameSeq: 7, mode: mode)]
        s.pump()
        let end = Date().addingTimeInterval(limit)
        while log.outcomes.isEmpty && Date() < end { try? await Task.sleep(nanoseconds: 10_000_000) }
    }

    @MainActor func returnMayGo(_ s: ClientSession, frame: UInt32, into now: AXContainer?) -> Bool? {
        s.readFocusContainer = { _ in now }
        s.readFocusOpener = { _ in nil }
        return s.focusCheck(WireCommand(cmdID: "c_2", line: "press return", frameSeq: frame, mode: "drive"),
                            .press(keys: ["return"]), backend: Executor(mode: .drive))?.allowsNow()
    }

    @MainActor @Test func theResultWaitsForTheWindowAndItsPicture() async {
        let (s, log) = session([Self.before, nil, Self.window])
        await open(s, log)
        #expect(log.outcomes.map(\.ok) == [true])
        #expect(log.pictures == 1 && log.readsAtPicture == 4)  // before, nil, window, window
        // The next turn's Return, written on the new picture, may go.
        #expect(returnMayGo(s, frame: 8, into: Self.window) == true)
    }

    /// What the key check is for stays refused.
    @MainActor @Test func aDialogTheModelDidNotSeeStillStopsTheKey() async {
        let (s, log) = session([Self.window])
        await open(s, log)
        // One that came up after the picture, whether or not a read saw it.
        #expect(returnMayGo(s, frame: 8, into: Self.dialog) == false)
        s.focusGuard.record(Self.dialog, at: s.clock.now())
        #expect(returnMayGo(s, frame: 8, into: Self.dialog) == false)
        #expect(returnMayGo(s, frame: 8, into: Self.window) == false)
        // And a Return written before the app was open, on the old picture.
        let (t, other) = session([Self.window])
        await open(t, other)
        #expect(returnMayGo(t, frame: 7, into: Self.window) == false)
    }

    @MainActor @Test func anAppWithNoFocusEndsTheWait() async {
        let (s, log) = session([nil])
        let from = Date()
        await open(s, log)
        let took = Date().timeIntervalSince(from)
        #expect(log.outcomes.map(\.ok) == [true] && log.pictures == 1)
        #expect(took >= ClientSession.OpenSettle.atMost - 0.1)
    }

    @MainActor @Test func aPictureThatNeverComesDoesNotHoldTheResult() async {
        let (s, log) = session([Self.window])
        s.sendPicture = { _ in log.pictures += 1 }
        await open(s, log)
        #expect(log.outcomes.map(\.ok) == [true] && log.pictures == 1)
    }

    @MainActor @Test func aStopWhileItWaitsReportsNothing() async {
        let (s, log) = session([nil])
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { s.userStop() }
        await open(s, log, limit: 2.5)
        #expect(log.outcomes.isEmpty && log.pictures == 0)
    }

    @MainActor @Test func onlyDriveWaits() async {
        let (s, log) = session([Self.window], mode: .background)
        await open(s, log, mode: "background")
        #expect(log.outcomes.map(\.ok) == [true] && log.pictures == 0)
        // Nor an `open` that failed.
        let (t, failed) = session([Self.window])
        t.executor.performOpen = { _, _ in "open_failed" }
        await open(t, failed)
        #expect(failed.outcomes.map(\.ok) == [false] && failed.pictures == 0)
    }

    @Test func thePictureIsNewAlsoWhenNothingChanged() throws {
        let (c, box) = try QuietStreamTests().capturer(quiet: 0)  // the stream speaks and a frame just went out
        usleep(2000)
        let asked = c.clock.now()
        var done = 0
        c.sendNow { done += 1 }
        c.queue.sync {}
        c.queue.sync {}
        #expect(box.frames.count == 1 && done == 1)
        #expect(box.frames.first.map { $0.ts >= asked } == true)
        // A newer frame went out while it was taken: that one stands.
        let (d, late) = try QuietStreamTests().capturer(quiet: 0, answer: false)
        d.sendNow { done += 1 }
        d.queue.sync {}
        d.queue.sync { d.lastSent = d.clock.now() }
        late.pending?(try SecureFieldMaskTests.white())
        d.queue.sync {}
        #expect(late.frames.isEmpty && done == 2)
    }
}

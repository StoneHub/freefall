import ApplicationServices
import CoreVideo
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
        s.sendPicture = { [weak s] _, done in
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

    /// A read that hangs ends neither the wait late nor the line twice, and
    /// what it saw, long ago when it comes back, is not taken for the focus.
    @MainActor @Test func aHangingReadDoesNotOutlastTheDeadline() async {
        let (s, log) = session([Self.window])
        let first = DispatchSemaphore(value: 0), others = DispatchSemaphore(value: 0)
        s.readFocus = { _ in
            log.taken += 1
            if log.taken == 1 {
                _ = first.wait(timeout: .now() + 20)
                return AXSearch.FocusRead(element: nil, container: Self.dialog)
            }
            _ = others.wait(timeout: .now() + 20)
            return AXSearch.FocusRead(element: nil, container: Self.window)
        }
        let from = Date()
        await open(s, log, limit: 15)
        #expect(log.outcomes.count == 1 && log.pictures == 1)
        #expect(Date().timeIntervalSince(from) < ClientSession.OpenSettle.atMost + 5)
        first.signal()
        try? await Task.sleep(nanoseconds: 500_000_000)
        #expect(log.outcomes.count == 1 && log.pictures == 1)
        #expect(!s.focusGuard.reads.contains { $0.container == Self.dialog })
        for _ in 0..<4 { others.signal() }
    }

    @MainActor @Test func aPictureThatNeverComesDoesNotHoldTheResult() async {
        let (s, log) = session([Self.window])
        s.sendPicture = { _, _ in log.pictures += 1 }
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
        let (c, box) = try QuietStreamTests().capturer(quiet: 0)
        let pb = try SecureFieldMaskTests.white()
        // The stream has sent this very screen a moment ago.
        c.queue.sync { c.process(pb, status: .complete, displayTime: nil, captured: nil) }
        c.queue.sync { c.process(pb, status: .complete, displayTime: nil, captured: nil) }
        #expect(box.frames.count == 1)
        usleep(2000)
        let asked = c.clock.now()
        var done = 0
        c.sendNow(if: { true }) { done += 1 }
        c.queue.sync {}
        c.queue.sync {}
        #expect(box.frames.count == 2 && done == 1)
        #expect(box.frames.last.map { $0.ts >= asked && $0.seq > box.frames[0].seq } == true)
    }

    /// A frame counts as the screen at the time it is sent, so an old picture
    /// must never go out late or after a newer one.
    @Test func anOldPictureIsNeverSent() throws {
        var done = 0
        // Newer pixels went out while it was taken.
        let (c, late) = try QuietStreamTests().capturer(quiet: 0, answer: false)
        c.sendNow(if: { true }) { done += 1 }
        c.queue.sync {}
        c.queue.sync { c.lastSentPixels = c.clock.now() }
        late.pending?(try SecureFieldMaskTests.white())
        c.queue.sync {}
        #expect(late.frames.isEmpty && done == 1)
        // It took too long: `open` has answered without it, or the user stopped.
        let (d, slow) = try QuietStreamTests().capturer(quiet: 0, answer: false)
        let late1 = d.clock.now() + 0.05
        d.sendNow(if: { d.clock.now() < late1 }) { done += 1 }
        d.queue.sync {}
        usleep(80_000)
        slow.pending?(try SecureFieldMaskTests.white())
        d.queue.sync {}
        #expect(slow.frames.isEmpty && done == 2)
        // Or it came in time, but masking and encoding it did not.
        let (f, busy) = try QuietStreamTests().capturer(quiet: 0)
        f.secureFields = { _ in usleep(120_000); return .mask([]) }
        let sent = f.lastSent
        let late2 = f.clock.now() + 0.1
        f.sendNow(if: { f.clock.now() < late2 }) { done += 1 }
        f.queue.sync {}
        f.queue.sync {}
        #expect(busy.asked == 1 && busy.frames.isEmpty && done == 3 && f.lastSent == sent)
        // The quiet stream asked first and is answered last.
        let (e, quiet) = try QuietStreamTests().capturer(quiet: 1.5, answer: false)
        e.queue.sync { e.quietTick() }
        let first = quiet.pending
        usleep(2000)
        e.sendNow(if: { true }) { done += 1 }
        e.queue.sync {}
        quiet.pending?(try SecureFieldMaskTests.white())
        e.queue.sync {}
        #expect(quiet.frames.count == 1 && done == 4)
        let old = try SecureFieldMaskTests.white()  // black: not what was sent since
        CVPixelBufferLockBaseAddress(old, [])
        memset(CVPixelBufferGetBaseAddress(old), 0, CVPixelBufferGetBytesPerRow(old) * 120)
        CVPixelBufferUnlockBaseAddress(old, [])
        first?(old)
        e.queue.sync {}
        #expect(quiet.frames.count == 1)
    }

    /// A frame of the stream captured before the picture was asked for can
    /// still be on its way: sent later, it shows the older screen.
    @Test func anOlderFrameSentMeanwhileDoesNotReplaceIt() throws {
        for known in [true, false] {
            let (c, box) = try QuietStreamTests().capturer(quiet: 0, answer: false)
            let old = c.clock.now()
            c.queue.sync { c.lastCallback = old }
            usleep(2000)
            var done = 0
            c.sendNow(if: { true }) { done += 1 }
            c.queue.sync {}
            let pb = try SecureFieldMaskTests.white()
            c.queue.sync { c.process(pb, status: .complete, displayTime: nil, captured: known ? old : nil) }
            #expect(box.frames.count == 1)
            box.pending?(pb)
            c.queue.sync {}
            #expect(box.frames.count == 2 && done == 1)
        }
    }

    /// The user stops after the picture was asked for: it is not sent.
    @MainActor @Test func aStopAlsoStopsThePicture() async throws {
        let (s, log) = session([Self.window])
        var wanted: (() -> Bool)?
        s.sendPicture = { w, _ in wanted = w; log.pictures += 1 }
        s.queue = [WireCommand(cmdID: "c_1", line: "open \"Notes\"", frameSeq: 7, mode: "drive")]
        s.pump()
        let end = Date().addingTimeInterval(10)
        while log.pictures == 0 && Date() < end { try? await Task.sleep(nanoseconds: 5_000_000) }
        let ask = try #require(wanted)
        #expect(ask())
        s.userStop()
        #expect(!ask())
        // And a picture that has come by then is dropped.
        let (c, box) = try QuietStreamTests().capturer(quiet: 0, answer: false)
        c.sendNow(if: ask) {}
        c.queue.sync {}
        box.pending?(try SecureFieldMaskTests.white())
        c.queue.sync {}
        #expect(box.frames.isEmpty)
    }
}

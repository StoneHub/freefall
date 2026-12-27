import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Focus after a line ran: read again within a second, and reported once more
/// when it has settled. The brain counts a report only when it came 1.2 s after
/// the line that moved focus (FOCUS_REPORT_LAG_S), and the client only sent
/// changes: on a screen that stood still no report ever counted, so the gate
/// asked about the next Return with "the focused element is unknown".
@Suite struct FocusFollowTests {
    final class Box<T>: @unchecked Sendable { var value: T; init(_ v: T) { value = v } }
    static let window = AXContainer(AXUIElementCreateApplication(90_001))
    static let sheet = AXContainer(AXUIElementCreateApplication(90_002))

    /// A session whose focus reads never leave the test.
    @MainActor func session(container: @escaping @Sendable () -> AXContainer? = { FocusFollowTests.window }) -> (ClientSession, Box<[Double]>) {
        var config = SessionConfig()
        config.inputTap = false
        let s = ClientSession(config: config)
        s.axTrusted = { true }
        s.readFocus = { _ in Self.read("Name", in: container()) }
        s.readFocusContainer = { _ in container() }
        s.readMenuSnapshot = { _ in nil }
        let states = Box<[Double]>([])
        s.connection.sentTap = { if $0.type == EventType.clientState { states.value.append(s.clock.now()) } }
        return (s, states)
    }

    static func read(_ title: String, in container: AXContainer? = FocusFollowTests.window) -> AXSearch.FocusRead {
        AXSearch.FocusRead(element: ("AXTextField", title, ""), container: container)
    }

    /// Focus reads that end only when the test lets them, in any order.
    final class SlowReads: @unchecked Sendable {
        private let lock = NSLock()
        private var gates: [DispatchSemaphore] = []
        private var answers: [AXSearch.FocusRead] = []
        var started: Int { lock.withLock { gates.count } }

        func read() -> AXSearch.FocusRead {
            let gate = DispatchSemaphore(value: 0)
            let i = lock.withLock { () -> Int in
                gates.append(gate)
                answers.append(AXSearch.FocusRead())
                return gates.count - 1
            }
            _ = gate.wait(timeout: .now() + 5)
            return lock.withLock { answers[i] }
        }

        func end(_ i: Int, _ answer: AXSearch.FocusRead) {
            lock.withLock { answers[i] = answer }
            lock.withLock { gates[i] }.signal()
        }
    }

    @MainActor func finish(_ s: ClientSession, _ line: String, id: String = "c_1") {
        let cmd = WireCommand(cmdID: id, line: line, frameSeq: 7, mode: "drive")
        s.inFlight = cmd
        s.busy = true
        s.finish(cmd, ExecOutcome(ok: true, via: "noop"))
    }

    func pause(_ s: Double) async { try? await Task.sleep(nanoseconds: UInt64(s * 1e9)) }

    /// Waits for `done`, however slow the machine is.
    @MainActor func until(_ done: () -> Bool) async {
        for _ in 0..<1000 where !done() { await pause(0.01) }
    }

    @MainActor @Test func aSettledReportComesEvenWhenNothingChanged() async {
        let (s, states) = session()
        finish(s, "press cmd+n")
        let ran = s.clock.now()
        await until { (states.value.last ?? 0) >= ran + 1.2 }
        #expect((states.value.last ?? 0) >= ran + 1.2, "states at \(states.value.map { $0 - ran })")
        #expect(s.lastState?.ax_focus?.after_cmd == "c_1")
    }

    @MainActor @Test func aNewLineTakesTheSettledReportOver() async {
        let (s, states) = session()
        finish(s, "press cmd+n")
        await pause(0.3)
        s.inFlight = WireCommand(cmdID: "c_2", line: "click 10 10", frameSeq: 7, mode: "drive")
        s.busy = true  // still running
        let from = states.value.count
        await pause(1.6)
        #expect(states.value.count == from)  // nothing is read or said while a line acts
    }

    /// calendar-008: the popover opened after the last read, half a second
    /// before the model's frame, so its Return was refused.
    @MainActor @Test func focusIsReadSoonAfterALine() async {
        let (s, _) = session()
        finish(s, "press cmd+n")
        // One read with the line's own report, one once focus has settled.
        await until { s.focusGuard.reads.count >= 3 }
        #expect(s.focusGuard.reads.count >= 3, "\(s.focusGuard.reads.count) reads")
    }

    /// real-064: `press cmd+n`, `wait 1000`, and the next turn's type was
    /// refused, because no read during the wait had seen the new window.
    @MainActor @Test func focusIsReadDuringAWaitAndNoOtherLine() async {
        for (line, reads) in [("wait 1000", true), ("click 10 10", false), ("press return", false)] {
            let (s, _) = session()
            s.inFlight = WireCommand(cmdID: "c_1", line: line, frameSeq: 7, mode: "drive")
            s.busy = true
            s.publishState()
            if reads { await until { !s.focusGuard.reads.isEmpty } } else { await pause(0.1) }
            #expect(s.focusGuard.reads.isEmpty == !reads, "\(line)")
        }
    }

    /// A read of an app that answers late must not undo a newer one: the gate
    /// would judge the next Return on the field that had focus before.
    @MainActor @Test func aReadThatEndsAfterANewerOneIsDropped() async throws {
        let (s, _) = session()
        let slow = SlowReads()
        s.readFocus = { _ in slow.read() }
        s.publishState()
        await until { slow.started == 1 }
        s.reportStateNow()
        await until { slow.started == 2 }
        try #require(slow.started == 2)
        slow.end(1, Self.read("Delete"))  // the newer read ends first
        await until { s.lastFocus != nil }
        slow.end(0, Self.read("Name", in: Self.sheet))
        await until { !s.readingFocus }
        #expect(!s.readingFocus)
        #expect(s.lastFocus?.title == "Delete")
        #expect(s.focusGuard.reads.map(\.container) == [Self.window])
        #expect(s.lastState?.ax_focus?.title == "Delete")
    }

    /// The settled read started while nothing ran and ends in the middle of a
    /// line: no report then, forced or not.
    @MainActor @Test func aSettledReadThatEndsWhileALineRunsSaysNothing() async throws {
        for (line, says) in [("click 10 10", false), ("wait 1000", true)] {
            let (s, states) = session()
            let slow = SlowReads()
            let clock = s.clock
            finish(s, "press cmd+n")
            let ran = clock.now()
            s.readFocus = { _ in clock.now() < ran + 1.3 ? Self.read("Name") : slow.read() }  // the quick reads are over by then
            await until { slow.started == 1 }
            try #require(slow.started == 1)
            s.inFlight = WireCommand(cmdID: "c_2", line: line, frameSeq: 7, mode: "drive")
            s.busy = true
            let from = states.value.count
            slow.end(0, Self.read("Name"))
            await pause(0.2)
            #expect((states.value.count > from) == says, "\(line)")
        }
    }

    /// The line's frame is gone from the history and only a wait ran since:
    /// the reads from before the wait still count, so a Return the gate
    /// judged in the window is refused in the sheet that came up during it.
    @MainActor @Test func aWaitDoesNotForgetTheWindowTheGateSaw() {
        for frame in [UInt32(7), nil] {
            let (s, _) = session(container: { Self.sheet })
            finish(s, "press cmd+n")
            let ran = s.clock.now()
            for (i, c) in [Self.window, Self.sheet, Self.sheet].enumerated() { s.focusGuard.record(c, at: ran + Double(i + 1) / 100) }
            usleep(50_000)
            finish(s, "wait 1000", id: "c_2")
            let check = s.focusCheck(WireCommand(cmdID: "c_3", line: "press return", frameSeq: frame, mode: "drive"),
                                     .press(keys: ["return"]), backend: Executor(mode: .drive))
            #expect(check?.allowsNow() == false, "frame \(String(describing: frame))")
        }
    }

    /// Reports are made on the main thread: asking where keys go must not
    /// wait for an app that is still launching, as the key itself does.
    @Test func aReportNeverWaitsForAnAppThatIsLaunching() {
        let e = Executor(mode: .background)
        e.resolveOpen = { _ in .app(path: "/Applications/Safari.app") }
        e.performOpen = { _, _ in nil }
        e.runningPID = { _ in nil }
        e.launchWait = 0
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        e.launchWait = 2
        let from = Date()
        #expect(e.keysPIDNow() == nil)
        #expect(Date().timeIntervalSince(from) < 0.5)
        e.runningPID = { _ in 4242 }
        #expect(e.keysPIDNow() == 4242)
        #expect(e.launchingPath != nil && e.lastPID == nil)  // asking changed nothing
    }

    /// In Drive keys go to the app in front. The app an element line last
    /// acted in (`lastPID`) says nothing about them once another one is in
    /// front; in Background it does.
    @Test func inDriveAReportNamesTheAppInFront() {
        for (mode, keys) in [(InputMode.drive, pid_t(20)), (.background, 10)] {
            let e = Executor(mode: mode)
            e.lastPID = 10  // press #3 there
            e.frontmostPID = { 20 }  // then `open` brought another app forward
            #expect(e.keysPIDNow() == keys)
        }
        let own = Executor(mode: .drive)
        own.lastPID = 10
        own.frontmostPID = { ProcessInfo.processInfo.processIdentifier }
        #expect(own.keysPIDNow() == nil)  // never Freefall, and never the app before it
        own.frontmostPID = { nil }
        #expect(own.keysPIDNow() == nil)
    }

    /// More reads must not push out the ones the guard compares with: a read
    /// from before the frame that saw another window still refuses the key.
    @Test func theReadsBeforeAFrameOutlastALongTurn() {
        var g = FocusGuard<Int>()
        g.record(2, at: 0.5)  // a sheet, gone by now
        g.record(1, at: 1)
        for i in 1...300 { g.record(1, at: 1 + Double(i) * 0.1) }  // 30 s at the quickest rate
        #expect(!g.allows(1, since: 1.05))
    }
}

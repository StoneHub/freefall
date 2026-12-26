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
        s.readFocus = { _ in ("AXTextField", "Name", "") }
        s.readFocusContainer = { _ in container() }
        s.readMenuSnapshot = { _ in nil }
        let states = Box<[Double]>([])
        s.connection.sentTap = { if $0.type == EventType.clientState { states.value.append(s.clock.now()) } }
        return (s, states)
    }

    @MainActor func finish(_ s: ClientSession, _ line: String, id: String = "c_1") {
        let cmd = WireCommand(cmdID: id, line: line, frameSeq: 7, mode: "drive")
        s.inFlight = cmd
        s.busy = true
        s.finish(cmd, ExecOutcome(ok: true, via: "noop"))
    }

    func pause(_ s: Double) async { try? await Task.sleep(nanoseconds: UInt64(s * 1e9)) }

    @MainActor @Test func aSettledReportComesEvenWhenNothingChanged() async {
        let (s, states) = session()
        finish(s, "press cmd+n")
        let ran = s.clock.now()
        for _ in 0..<60 where (states.value.last ?? 0) < ran + 1.2 { await pause(0.05) }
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
        await pause(0.65)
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
            await pause(0.1)
            #expect(s.focusGuard.reads.isEmpty == !reads, "\(line)")
        }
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

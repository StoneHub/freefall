import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// After a line refused as stale the client reports the app in front, changed
/// or not: the brain holds the next key until such a report. Nothing is posted
/// and no process is read here.
@Suite struct StaleReportTests {
    @MainActor func session() -> (ClientSession, () -> [String]) {
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = true
        config.captureEnabled = false
        config.inputTap = false
        let s = ClientSession(config: config)
        s.appForAX = { _, _ in nil }
        s.readFocusContainer = { _ in nil }
        var sent: [String] = []
        s.connection.sentTap = { sent.append($0.type) }
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1)
        s.latest = Mapping(shotW: 1000, shotH: 1000, display: display)
        // The model clicks on frame 7; the screen changed there since.
        s.history.record(seq: 7, ts: -10, changedRect: nil)
        s.history.record(seq: 8, ts: -9, changedRect: [0, 0, 1000, 1000])
        s.publishState(force: true)  // what the brain knows already
        return (s, { sent })
    }

    @MainActor func refuse(_ s: ClientSession, _ sent: () -> [String]) async {
        var error: String?
        s.events.commandDone = { _, out in error = out.error }
        s.queue = [WireCommand(cmdID: "c_1", line: "click 300 300", frameSeq: 7, mode: "drive")]
        s.pump()
        for _ in 0..<200 where error == nil { try? await Task.sleep(nanoseconds: 10_000_000) }
        #expect(error == "stale_target" && sent().last == EventType.commandResults, "\(sent())")
    }

    @MainActor @Test func aRefusedClickIsFollowedByAReportAlsoWhenNothingChanged() async {
        let (s, sent) = session()
        await refuse(s, sent)
        for _ in 0..<100 where sent().last != EventType.clientState { try? await Task.sleep(nanoseconds: 10_000_000) }
        #expect(sent().suffix(2) == [EventType.commandResults, EventType.clientState], "\(sent())")
    }

    @MainActor @Test func aStopEndsIt() async {
        let (s, sent) = session()
        await refuse(s, sent)
        s.userStop()
        let before = sent().count
        try? await Task.sleep(nanoseconds: 400_000_000)
        #expect(sent().count == before, "\(sent())")
    }
}

import CoreGraphics
import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

@Suite struct OverlayResetTests {
    @Test func transcriptBubbleFadesAndExpiresInsteadOfStickingForever() throws {
        let now = 10.0
        let model = BuddyModel()
        model.clock = { now }

        // On-device push-to-talk fallback calls transcript(_:) on the 2nd+ utterance.
        model.transcript("Draw me a picture of a blue whale")
        let bubble = try #require(model.bubble)
        #expect(bubble.style == .transcript)
        #expect(!bubble.streaming)
        #expect(bubble.visible(at: now) == bubble.text.count)
        #expect(bubble.opacity(at: now + 1.0) == 1)
        #expect(!bubble.expired(at: now + 1.0))

        // After the hold window, it fades and clears in advance().
        model.advance(pointer: .zero, now: now + 5.0)
        #expect(model.bubble == nil)
    }

    @Test func streamingTranscriptBubbleFinalizesAndExpiresEvenIfStreamStopsWithoutFinal() throws {
        var now = 20.0
        let model = BuddyModel()
        model.clock = { now }

        model.streamBubble("Show me a picture", style: .transcript, final: false)
        #expect(model.bubble?.streaming == true)

        // Updating keeps it alive.
        now = 21.5
        model.streamBubble("Show me a picture of a blue whale", style: .transcript, final: false)
        #expect(model.bubble?.expired(at: 23.0) == false)

        // If the stream is cut off without final: true, it still expires cleanly.
        model.advance(pointer: .zero, now: 27.0)
        #expect(model.bubble == nil)
    }

    @Test func pausedStateAutoResetsToIdleAfterFourSecondsAndCanBeDismissedImmediately() {
        var now = 50.0
        let model = BuddyModel()
        model.clock = { now }
        var resets = 0
        model.onStateReset = { resets += 1 }

        // Interrupted by user input sends label "Paused".
        model.setLabel("Paused")
        #expect(model.state == .paused && model.labelText == "Paused")

        model.advance(pointer: .zero, now: 53.5)
        #expect(model.state == .paused)

        model.advance(pointer: .zero, now: 54.1)
        #expect(model.state == .idle && model.labelText.isEmpty)
        #expect(resets == 1)

        // Double-Esc sets .paused ("Stopped"); clicking dismiss clears it immediately.
        now = 60.0
        model.set(state: .paused, text: "Stopped")
        #expect(model.state == .paused && model.labelText == "Stopped")
        model.dismissFinishedPill()
        #expect(model.state == .idle && model.labelText.isEmpty)
        #expect(resets == 2)
    }

    @Test func finishTaskResetsStuckActiveStatesConfirmPreviewAndStreamingBubble() {
        var now = 100.0
        let model = BuddyModel()
        model.clock = { now }
        var confirmReplies: [(String, Bool)] = []
        model.onConfirm = { confirmReplies.append(($0, $1)) }

        // Waiting + pending confirm + preview + streaming bubble.
        model.preview(to: CGPoint(x: 400, y: 300))
        model.requestConfirm(id: "c-stuck", summary: "Press Send", countdown: 10)
        model.streamBubble("Still streaming...", style: .say, final: false)
        #expect(model.state == .waiting && model.confirm != nil && model.previewing)
        #expect(model.bubble?.streaming == true)

        model.finishTask(stopped: true, listening: false)
        #expect(model.state == .idle && model.labelText.isEmpty)
        #expect(model.confirm == nil)
        #expect(!model.previewing)
        #expect(confirmReplies.count == 1 && confirmReplies[0] == ("c-stuck", false))
        #expect(model.bubble?.streaming == false)

        // Finalized bubble expires cleanly on advance().
        model.advance(pointer: .zero, now: 106.0)
        #expect(model.bubble == nil)

        // When mic is open (Live), finishTask returns to .listening instead of .idle.
        now = 110.0
        model.set(state: .thinking)
        model.finishTask(stopped: true, listening: true)
        #expect(model.state == .listening && model.labelText == "Listening")
    }

    @Test func activePillRectIgnoresEmptyOrHiddenOrIdlePills() {
        let model = BuddyModel()
        model.pillRect = CGRect(x: 100, y: 100, width: 80, height: 26)
        #expect(OverlayController.activePillRect(for: model) == nil, "idle state has no active pill")

        model.set(state: .thinking)
        #expect(OverlayController.activePillRect(for: model) == CGRect(x: 98, y: 98, width: 84, height: 30))

        model.visible = false
        #expect(OverlayController.activePillRect(for: model) == nil, "hidden buddy has no active pill")

        model.visible = true
        model.pillRect = CGRect(x: 100, y: 100, width: 0, height: 0)
        #expect(OverlayController.activePillRect(for: model) == nil, "empty geometry never takes clicks")
    }
}

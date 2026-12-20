import Testing
import FreefallCore
@testable import FreefallClient

@Suite struct BuddyBubbleStreamingTests {
    @Test func streamingLiveSayPreservesStartShowsTextImmediatelyAndExtendsLifetime() throws {
        var now = 10.0
        let model = BuddyModel()
        model.clock = { now }

        model.streamBubble("Hello", style: .say, final: false)
        let first = try #require(model.bubble)
        #expect(first.start == 10.0)
        #expect(first.visible(at: 10.0) == first.text.count)
        #expect(first.visible(at: 9.95) == first.text.count)
        #expect(first.opacity(at: 10.0) == 1)

        // Chunk 2 extends the text while preserving start and keeping all chars visible.
        now = 11.5
        model.streamBubble("Hello world, still streaming", style: .say, final: false)
        let second = try #require(model.bubble)
        #expect(second.start == 10.0)
        #expect(second.updated == 11.5)
        #expect(second.visible(at: 11.5) == second.text.count)
        #expect(second.opacity(at: 11.5) == 1)

        // Long reply stays alive past the initial start's expiry window.
        now = 15.0
        model.streamBubble("Hello world, still streaming a much longer answer now", style: .say, final: false)
        let third = try #require(model.bubble)
        #expect(third.start == 10.0)
        #expect(third.updated == 15.0)
        #expect(!third.expired(at: 17.5))
        #expect(third.opacity(at: 17.5) == 1)
        #expect(third.visible(at: 15.0) == third.text.count)

        // Final chunk keeps start, does not drop visible chars, and expires after hold.
        now = 15.4
        model.streamBubble("Hello world, still streaming a much longer answer now.", style: .say, final: true)
        let done = try #require(model.bubble)
        #expect(done.start == 10.0)
        #expect(done.updated == 15.4)
        #expect(!done.streaming)
        #expect(done.visible(at: 15.4) == done.text.count)
        #expect(!done.expired(at: 18.0))
        #expect(done.expired(at: 20.0))
    }

    @Test func streamingTranscriptUpdatesInPlaceAcrossSlidingWindow() throws {
        var now = 2.0
        let model = BuddyModel()
        model.clock = { now }

        model.streamBubble("initial chunk of words", style: .transcript, final: false)
        let first = try #require(model.bubble)
        #expect(first.start == 2.0)

        // Sliding 400-char tail no longer has the first string as a prefix.
        now = 3.2
        model.streamBubble("chunk of words and more words", style: .transcript, final: false)
        let second = try #require(model.bubble)
        #expect(second.start == 2.0)
        #expect(second.updated == 3.2)
        #expect(second.text == "chunk of words and more words")
        #expect(second.visible(at: 3.2) == second.text.count)
    }

    @Test func oneShotSayStillTypesOnFromStart() throws {
        let now = 5.0
        let model = BuddyModel()
        model.clock = { now }

        model.say("Found Jev. One result.")
        let b = try #require(model.bubble)
        #expect(b.start == 5.0)
        #expect(!b.instant)
        #expect(b.visible(at: 5.0) == 0)
        #expect(b.visible(at: 5.1) < b.text.count)
        #expect(b.visible(at: 6.0) == b.text.count)
        #expect(b.expired(at: 12.0))
    }

    @Test func liveTranscriptSessionEventStreamsWithoutResettingStart() throws {
        var now = 20.0
        let overlay = OverlayController()
        overlay.model.clock = { now }
        let session = ClientSession(config: SessionConfig(), overlay: overlay)

        let e1 = Envelope(type: EventType.liveTranscript, ts: 1,
                          data: ["role": "agent", "text": "One", "final": false])
        session.handle(e1)
        let b1 = try #require(overlay.model.bubble)
        #expect(b1.start == 20.0)
        #expect(b1.visible(at: 20.0) == 3)

        now = 21.0
        let e2 = Envelope(type: EventType.liveTranscript, ts: 2,
                          data: ["role": "agent", "text": "One two three", "final": false])
        session.handle(e2)
        let b2 = try #require(overlay.model.bubble)
        #expect(b2.start == 20.0)
        #expect(b2.updated == 21.0)
        #expect(b2.visible(at: 21.0) == 13)
        #expect(b2.opacity(at: 21.0) == 1)
    }
}

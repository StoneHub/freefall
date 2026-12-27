import Combine
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Drawing on screen, client side (docs/draw.md). Offline: no capture, no
/// shown windows, no real screen reads (the window and password-field lookup
/// is a fake), nothing posted.
@MainActor @Suite struct DrawClientTests {
    let m = Mapping(shotW: 1000, shotH: 500, display: DisplayGeometry(id: 1, x: 100, y: 50, widthPt: 500, heightPt: 250, scale: 2))

    @discardableResult
    func waitUntil(_ cond: () -> Bool, timeout: Double = 3) async -> Bool {
        let end = Date().addingTimeInterval(timeout)
        while !cond() && Date() < end { try? await Task.sleep(nanoseconds: 10_000_000) }
        return cond()
    }

    /// A Guide session with an overlay (never shown) and a fake screen.
    func session(fields: [CGRect] = [], mode: InputMode = .guide) -> (ClientSession, Box<[(String, ExecOutcome)]>, Box<[DrawEvent]>) {
        var cfg = SessionConfig()
        cfg.mode = mode
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: OverlayController())
        s.latest = m
        s.drawLookup = { _, _, window in (window ? (id: 9, origin: CGPoint(x: 100, y: 50), pid: 1) : nil, fields) }
        let done = Box<[(String, ExecOutcome)]>([])
        let events = Box<[DrawEvent]>([])
        s.events.commandDone = { c, out in done.value.append((c.line, out)) }
        s.overlay?.drawing.store.onEvent = { events.value.append($0) }
        return (s, done, events)
    }

    final class Box<T> { var value: T; init(_ v: T) { value = v } }

    /// Sends `lines` and waits until every one is acknowledged. It returns as
    /// soon as they are, so the timeout is only a guard against a hang; a
    /// slow runner that runs out of it fails here as a timeout, never later
    /// as a wrong count.
    func run(_ s: ClientSession, _ done: Box<[(String, ExecOutcome)]>, _ lines: [String], mode: String = "guide",
             timeout: Double = 60) async {
        let before = done.value.count
        s.queue += lines.enumerated().map { WireCommand(cmdID: "c\(before + $0.offset)", line: $0.element, mode: mode) }
        s.pump()
        if !(await waitUntil({ done.value.count == before + lines.count }, timeout: timeout)) {
            Issue.record("timeout: \(done.value.count - before) of \(lines.count) lines acknowledged in \(timeout) s: \(lines.first ?? "")")
        }
    }

    @Test func drawLinesAreShownAndAcknowledged() async throws {
        let (s, done, _) = session()
        let store = try #require(s.overlay?.drawing.store)
        await run(s, done, [#"box 100 100 200 100 "Save" @save keep"#, #"step 1 300 300 "First""#, "pen 100 400 100 0 0 -50",
                            "answer \"## Export\\n1. File > Export\\n2. Pick PDF\"", "arrow 50 50 300 150 color=blue"])
        #expect(done.value.allSatisfy { $0.1.ok && $0.1.via == "overlay" }, "\(done.value.map(\.1.error))")
        #expect(store.items.count == 5)
        let box = try #require(store.items.first { $0.name == "save" })
        #expect(box.keep && box.window == 9 && abs(box.place.rect.width - 100) < 0.01)  // 200 px = 100 pt
        #expect(store.items.first { $0.spec.shape == .answer }?.keep == true)
        #expect(store.items.first { $0.spec.shape == .arrow }?.spec.color == "blue")
        // erase @id, then clear.
        await run(s, done, ["erase @save"])
        #expect(store.items.count == 4 && !store.items.contains { $0.name == "save" })
        await run(s, done, ["clear"])
        #expect(store.items.isEmpty)
        #expect(s.executor.postedCount == 0)
    }

    @Test func drawLinesRunInEveryModeAndPostNothing() async {
        for mode in [InputMode.dryRun, .background] {
            let (s, done, _) = session(mode: mode)
            await run(s, done, [#"box 10 10 50 50 "Next""#], mode: mode.rawValue)
            #expect(done.value.first?.1.ok == true, "\(mode)")
            #expect(s.overlay?.drawing.store.items.count == 1)
            #expect(s.executor.postedCount == 0)
        }
    }

    @Test func neverOverAPasswordField() async {
        // The fake app has a password field at 150,100 (global points): line 300 100 in frame px.
        let (s, done, _) = session(fields: [CGRect(x: 240, y: 90, width: 120, height: 24)])
        await run(s, done, ["box 260 60 200 120", "box 0 0 40 40"])
        #expect(done.value[0].1.error?.hasPrefix("draw_secure_field") == true)
        #expect(done.value[1].1.ok)
        #expect(s.overlay?.drawing.store.items.count == 1)
    }

    @Test func limitsOnScreen() async throws {
        let (s, done, _) = session()
        // Every line is acknowledged before the next check: a public macOS
        // runner takes more than 3 s for these 39 lines, and counting while
        // they still come in mixed the batches up.
        let kept = DrawLimits.maxKept + 1
        await run(s, done, (0..<kept).map { "box 10 10 20 20 @k\($0) keep" })
        try #require(done.value.count == kept, "\(done.value.count) of \(kept) acknowledged")
        let errors = done.value.compactMap(\.1.error)
        #expect(errors.count == 1 && errors[0].hasPrefix("draw_limit"))
        #expect(s.overlay?.drawing.store.board.kept == DrawLimits.maxKept)
        // A drawing that is not kept fades after DrawLimits.life on the real
        // clock, so on a slow runner the oldest circles may be gone before the
        // count. What must hold at any speed: every circle is drawn (a full
        // screen pushes out the oldest, never refuses), the kept ones stay,
        // and the circles left are the newest ones, in order.
        let t0 = BuddyModel.now
        let circles = DrawLimits.maxOnScreen - DrawLimits.maxKept + 14  // more than fit
        await run(s, done, (0..<circles).map { "circle 100 100 \($0 + 5)" })
        let elapsed = BuddyModel.now - t0
        try #require(done.value.count == kept + circles, "\(done.value.count - kept) of \(circles) circles acknowledged after \(elapsed) s")
        #expect(done.value.suffix(circles).allSatisfy { $0.1.ok }, "\(done.value.suffix(circles).compactMap(\.1.error))")
        let store = try #require(s.overlay?.drawing.store)
        #expect(store.board.kept == DrawLimits.maxKept)
        #expect(store.items.count <= DrawLimits.maxOnScreen)
        // Each circle is 1 pt wider than the one before (1 px radius = 0.5 pt).
        let widths = store.items.filter { !$0.keep }.map { Double($0.place.rect.width) }
        let newest = try #require(widths.last)
        #expect(abs(newest - Double(circles + 4)) < 0.01, "the newest circle must stay: \(widths)")
        #expect(!widths.isEmpty && widths.count <= DrawLimits.maxOnScreen - DrawLimits.maxKept)
        #expect(widths.enumerated().allSatisfy { abs($0.element - (newest - Double(widths.count - 1 - $0.offset))) < 0.01 },
                "\(widths)")
        // Faster than one life: nothing has faded, so the screen is exactly full.
        if elapsed < DrawLimits.life {
            #expect(store.items.count == DrawLimits.maxOnScreen, "elapsed \(elapsed) s")
        }
    }

    @Test func pausedDrawingRefusesAndTellsTheBrain() async {
        let (s, done, events) = session()
        s.overlay?.drawing.store.setPaused(true)
        await run(s, done, ["box 10 10 20 20"])
        #expect(done.value[0].1.error?.hasPrefix("draw_paused") == true)
        #expect(events.value.map(\.kind) == ["paused"])
        s.overlay?.drawing.store.setPaused(false)
        #expect(events.value.map(\.kind) == ["paused", "resumed"])
    }

    @Test func escOnceClearsDrawingsAndTheBrainHearsIt() async throws {
        let (s, done, events) = session()
        await run(s, done, ["box 10 10 20 20 @a keep", #"answer "Hi""#])
        let store = try #require(s.overlay?.drawing.store)
        #expect(store.items.count == 2)
        s.escapePressed()
        #expect(store.items.isEmpty)
        #expect(events.value.last == DrawEvent(kind: .cleared, ids: ["a"], byUser: true))
        // Esc with nothing on screen says nothing.
        s.escapePressed()
        #expect(events.value.count == 1)
        #expect(!s.stopped)  // one Esc never stops the session; Esc twice does (InputArbiter)
    }

    @Test func aClickOnTheOutlineDismissesButTheInsideStaysClickThrough() throws {
        let store = DrawingStore()
        var events: [DrawEvent] = []
        store.onEvent = { events.append($0) }
        let box = DrawItem(spec: DrawSpec(shape: .box, text: "Save", id: "save"),
                           place: DrawPlacement(rect: CGRect(x: 100, y: 100, width: 200, height: 80)), start: 0)
        try store.add(box)
        let t = 1.0
        func hit(_ p: CGPoint, hover: String? = nil) -> DrawHit? {
            DrawHitTest.hit(p, items: store.items, cards: store.cardFrames, hover: hover, time: t, bounds: { _ in nil })
        }
        #expect(hit(CGPoint(x: 100, y: 140)) == .shape(box.id))  // on the left edge
        #expect(hit(CGPoint(x: 200, y: 140)) == nil)  // inside: the app under it gets the click
        #expect(hit(CGPoint(x: 320, y: 140)) == .shape(box.id))  // the label beside the box
        #expect(hit(CGPoint(x: 300, y: 100), hover: box.id) == .close(box.id))  // the close button
        store.cardFrames["x"] = CGRect(x: 500, y: 500, width: 100, height: 100)
        #expect(hit(CGPoint(x: 550, y: 550)) == nil)  // a frame without its card is ignored
        store.dismiss(id: box.id)
        #expect(store.items.isEmpty && events == [DrawEvent(kind: .dismissed, ids: ["save"], byUser: true)])
    }

    @Test func answerCardMarkdownHasNoLiveLinks() {
        let a = AnswerCard.attributed("**Open** [the docs](https://evil.example/x) or <https://evil.example/y>")
        #expect(!a.runs.contains { $0.link != nil })
        #expect(String(a.characters).contains("the docs"))
        #expect(a.runs.contains { $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true })  // bold stays
    }

    @Test func drawnWordsCarryTheFreefallMark() {
        // Every label pill makes room for the mark before its words.
        let plain = DrawMetrics.textSize("Save", font: DrawMetrics.labelFont, width: 280).width
        #expect(DrawMetrics.labelRect("Save", icon: nil, at: .zero).width == plain + 20 + DrawMetrics.markSpan)
        // Note cards have the "Freefall" header line.
        let text = "Sends to the whole team."
        let body = DrawMetrics.textSize(text, font: DrawMetrics.cardFont, width: DrawMetrics.cardWidth - 36).height
        #expect(DrawMetrics.cardSize(text, icon: nil).height == body + 22 + DrawMetrics.cardHeader)
    }

    @Test func movedIsSentOncePerDrawingAfterItSettles() throws {
        let store = DrawingStore()
        var events: [DrawEvent] = []
        store.onEvent = { events.append($0) }
        var named = DrawItem(spec: DrawSpec(shape: .box, id: "save"), place: DrawPlacement(rect: CGRect(x: 10, y: 10, width: 50, height: 20)), start: 0)
        named.window = 42
        var unnamed = DrawItem(spec: DrawSpec(shape: .box), place: DrawPlacement(rect: CGRect(x: 100, y: 10, width: 50, height: 20)), start: 0)
        unnamed.window = 42
        try store.add(named)
        try store.add(unnamed)
        // A window dragged for a second: 8 tracker ticks a second, 60 frames a second.
        var t = 1.0
        for _ in 0..<8 {
            store.move(window: 42, dx: 5, dy: 0, at: t)
            store.settleMoves(at: t + 0.05)
            t += 0.125
        }
        #expect(events.isEmpty)  // still moving: the brain hears nothing yet
        store.settleMoves(at: t + 0.6)
        #expect(events == [DrawEvent(kind: .moved, ids: ["save"], byUser: false), DrawEvent(kind: .moved, byUser: false)])
        store.settleMoves(at: t + 2)
        #expect(events.count == 2)  // once, not again
        #expect(store.items.first { $0.id == named.id }?.place.rect.minX == 50)
    }

    @Test func capabilitiesSayWhatTheClientDraws() {
        var cfg = SessionConfig()
        #expect(ClientSession(config: cfg).capabilities.contains("draw") == false)  // no overlay (freefall-client)
        let withOverlay = ClientSession(config: cfg, overlay: OverlayController()).capabilities
        #expect(withOverlay.contains("draw") && withOverlay.contains("draw.visible"))
        cfg.drawingsVisible = false
        #expect(!ClientSession(config: cfg, overlay: OverlayController()).capabilities.contains("draw.visible"))
        cfg.drawingsVisible = true
        cfg.captureMode = .app
        cfg.targetApp = "FixtureApp"
        // Private mode frames never hold the drawing layer.
        #expect(!ClientSession(config: cfg, overlay: OverlayController()).capabilities.contains("draw.visible"))
    }

    @Test func hidingDrawingsFromTheModelReachesTheCaptureFilter() {
        let c = DrawOverlayController()
        c.setVisibleToModel(false)
        #expect(OwnWindows.drawLayer().visible == false)
        let f = OwnWindowFilter.choose(includeOwn: false, drawVisible: OwnWindows.drawLayer().visible, drawWindows: [77])
        #expect(!f.shows(77, isOurs: true))  // frames sent to the model exclude the drawing layer
        c.setVisibleToModel(true)
        #expect(OwnWindows.drawLayer().visible)
    }

    @Test func theCompanionFollowsThePen() {
        let b = BuddyModel()
        let pts = [CGPoint(x: 100, y: 100), CGPoint(x: 300, y: 100)]
        let delay = b.trace(pts, duration: 1)
        guard !Theme.Motion.reduce else { #expect(delay == 0); return }
        #expect(delay > 0.5)
        let t0 = BuddyModel.now + delay
        b.advance(pointer: .zero, now: t0 + 0.5)
        #expect(abs(b.pose.tip.x - 200) < 2 && abs(b.pose.tip.y - 100) < 2)
        b.advance(pointer: .zero, now: t0 + 1.2)
        b.advance(pointer: .zero, now: t0 + 1.3)  // done: it stays where the pen stopped
        #expect(abs(b.pose.tip.x - 300) < 2)
    }

    @Test func drawLayerRendersOffscreen() throws {
        // The same view the panels use, rendered without a window (as the screenshots are).
        let items = [
            DrawItem(spec: DrawSpec(shape: .box, text: "Save"), place: DrawPlacement(rect: CGRect(x: 20, y: 20, width: 120, height: 40)), start: 0),
            DrawItem(spec: DrawSpec(shape: .answer, text: "## Hi\n1. One\n2. Two"),
                     place: DrawPlacement(rect: .zero, anchor: .zero), start: 0),
        ]
        let view = DrawLayerContent(items: items, time: 2, bounds: CGRect(x: 0, y: 0, width: 600, height: 400), reduceMotion: true)
        let image = DrawShots.render(view, size: CGSize(width: 600, height: 400), scale: 1)
        #expect(image != nil && image!.width == 600)
    }

    @Test func defaultLifeIsThreeMinutesAndClearAllHitsTopRight() throws {
        let store = DrawingStore()
        #expect(store.defaultLife == 180)
        let bounds = CGRect(x: 0, y: 0, width: 1200, height: 800)
        // Only cards -> no clear-all shape button.
        let card = DrawItem(spec: DrawSpec(shape: .answer, text: "Hi"), place: DrawPlacement(rect: .zero, anchor: .zero), start: 0)
        #expect(DrawMetrics.clearAllRect(for: [card], in: bounds) == nil)
        // Two strokes -> clear-all button sits near their union top-right and hits `.clearAll`.
        let a = DrawItem(spec: DrawSpec(shape: .circle), place: DrawPlacement(rect: CGRect(x: 200, y: 200, width: 80, height: 80)),
                         start: 0, life: store.defaultLife)
        let b = DrawItem(spec: DrawSpec(shape: .box), place: DrawPlacement(rect: CGRect(x: 320, y: 240, width: 100, height: 60)),
                         start: 0, life: store.defaultLife)
        #expect(a.until > 180)
        let clearRect = try #require(DrawMetrics.clearAllRect(for: [a, b], in: bounds))
        #expect(clearRect.minX >= 420 && clearRect.maxX <= bounds.maxX - 14)
        #expect(clearRect.minY >= 44)
        let center = CGPoint(x: clearRect.midX, y: clearRect.midY)
        let hit = DrawHitTest.hit(center, items: [a, b], cards: [:], hover: nil, time: 10, bounds: { _ in bounds })
        #expect(hit == .clearAll)
    }

    @Test func drawingStoreSkipsRedrawTicksWhileStaticAndExpiresAtTimeout() throws {
        let store = DrawingStore()
        let item = DrawItem(spec: DrawSpec(shape: .box), place: DrawPlacement(rect: CGRect(x: 100, y: 100, width: 80, height: 40)),
                            start: 10, life: 180, drawTime: 0.45)
        try store.add(item)
        // Finish draw-in animation.
        store.tick(10.4)
        #expect(store.now == 10.4)
        store.tick(10.5)
        #expect(store.now == 10.5)
        // Static middle of 3-minute hold: `now` stays parked (zero 60 Hz redraw churn).
        store.tick(60.0)
        #expect(store.now == 10.5)
        #expect(store.items.count == 1)
        // Near fade-out (`until` = 190.45): resumes animating smoothly and expires after fade.
        store.tick(190.5)
        #expect(store.now == 190.5)
        #expect(store.items.count == 1)
        store.tick(191.5)
        #expect(store.items.isEmpty)
        #expect(store.now == 191.5)
    }

    @Test func thirteenMarkBatchUsesOneGroupedRedrawAndOneUndoStep() async throws {
        let (s, done, _) = session()
        let store = try #require(s.overlay?.drawing.store)
        var notifications = 0
        let cancellable = store.objectWillChange.sink { notifications += 1 }
        defer { cancellable.cancel() }

        let lines = (0..<13).map { i in "box \(20 + i * 60) 100 40 40 @m\(i) group=sketch pace=instant" }
        await run(s, done, lines)
        #expect(done.value.count == 13 && done.value.allSatisfy { $0.1.ok })
        #expect(store.items.count == 13)
        #expect(notifications == 1)  // ONE grouped redraw for the entire 13-mark sketch
        #expect(store.items.allSatisfy { $0.drawTime == 0 && $0.spec.group == "sketch" })

        // Instant items are immediately static (zero extra tick redraw churn).
        let baseNow = store.now
        store.tick(baseNow + 10)
        #expect(store.now == baseNow)

        // One undo reverts the entire 13-mark grouped batch.
        await run(s, done, ["undo"])
        #expect(done.value.last?.1.ok == true)
        #expect(store.items.isEmpty)

        // Undo on empty stack fails honestly.
        await run(s, done, ["undo"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_undo_empty") == true)
    }

    @Test func batchClearAndRedrawIsOneReversibleChange() async throws {
        let (s, done, _) = session()
        let store = try #require(s.overlay?.drawing.store)
        await run(s, done, ["circle 80 80 20 @first"])
        await run(s, done, ["clear", "circle 100 100 20 @second"])
        #expect(store.items.map(\.name) == ["second"])
        await run(s, done, ["undo"])
        #expect(store.items.map(\.name) == ["first"])
        await run(s, done, ["undo"])
        #expect(store.items.isEmpty)
    }

    @Test func batchHonestPartialReceiptSkipsSecureFieldMarkOnly() async throws {
        // Password field at global (240, 90, 60, 40) -> frame px (280..400, 80..160).
        let (s, done, _) = session(fields: [CGRect(x: 240, y: 90, width: 60, height: 40)])
        let store = try #require(s.overlay?.drawing.store)
        var notifications = 0
        let cancellable = store.objectWillChange.sink { notifications += 1 }
        defer { cancellable.cancel() }

        var lines = (0..<13).map { i in "box \(20 + i * 20) 300 16 16 @ok\(i) group=g1 pace=instant" }
        lines[4] = "box 290 90 40 40 @blocked group=g1 pace=instant"
        await run(s, done, lines)
        #expect(done.value.count == 13)
        #expect(done.value[4].1.ok == false && done.value[4].1.error?.hasPrefix("draw_secure_field") == true)
        #expect(done.value.enumerated().filter { $0.offset != 4 }.allSatisfy { $0.element.1.ok })
        #expect(store.items.count == 12 && store.board.item(named: "blocked") == nil)
        #expect(notifications == 1)
    }

    @Test func presentationPaceStaggersMarksAndInstantHasZeroDuration() async throws {
        let (s, done, _) = session()
        let store = try #require(s.overlay?.drawing.store)
        let lines = (0..<4).map { i in "box \(20 + i * 100) 100 50 50 @p\(i) group=pres pace=presentation" }
        await run(s, done, lines)
        #expect(store.items.count == 4)
        for i in 0..<3 {
            #expect(store.items[i + 1].start > store.items[i].start)
        }
        #expect(store.items.allSatisfy { $0.drawTime > 0.45 })
    }

    @Test func replaySequenceReplaceRepositionSecureFieldAndUserEscSafety() async throws {
        let fields = Box<[CGRect]>([])
        var cfg = SessionConfig()
        cfg.mode = .guide
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: OverlayController())
        s.latest = m
        s.drawLookup = { _, _, window in (window ? (id: 9, origin: CGPoint(x: 100, y: 50), pid: 1) : nil, fields.value) }
        let done = Box<[(String, ExecOutcome)]>([])
        s.events.commandDone = { c, out in done.value.append((c.line, out)) }
        let store = try #require(s.overlay?.drawing.store)

        // 1. Draw a named group + one separate mark.
        await run(s, done, [
            #"box 100 100 80 40 "Old" @head group=bird pace=instant"#,
            "circle 240 120 20 @wing group=bird pace=instant",
            "box 600 300 40 40 @other group=other pace=instant",
        ])
        #expect(store.items.count == 3)
        let headX0 = try #require(store.board.item(named: "head")?.place.rect.minX)

        // 2. Named mark replace without repeating group preserves group=bird.
        await run(s, done, [#"box 100 100 80 40 "New" @head pace=instant"#])
        #expect(store.board.item(named: "head")?.spec.text == "New")
        #expect(store.board.item(named: "head")?.spec.group == "bird")

        // 3. Reposition group=bird by (+100 px, -40 px) -> (+50 pt, -20 pt).
        await run(s, done, ["reposition group=bird 100 -40"])
        #expect(done.value.last?.1.ok == true)
        let headX1 = try #require(store.board.item(named: "head")?.place.rect.minX)
        #expect(abs(headX1 - (headX0 + 50)) < 0.01)

        // 4. Reposition into a password field is refused and leaves every mark untouched.
        fields.value = [CGRect(x: headX1 + 40, y: 60, width: 100, height: 80)]
        await run(s, done, ["reposition group=bird 100 0"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_secure_field") == true)
        #expect(abs((store.board.item(named: "head")?.place.rect.minX ?? 0) - headX1) < 0.01)

        // An undo to the old coordinates must check those fields, even for unchanged IDs.
        fields.value = [CGRect(x: headX0, y: 100, width: 40, height: 20)]
        await run(s, done, ["undo"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_secure_field") == true)
        #expect(store.board.item(named: "head")?.place.rect.minX == headX1)

        // 5. Missing targets return draw_not_found honestly.
        fields.value = []
        await run(s, done, ["reposition group=missing 20 0"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_not_found") == true)
        await run(s, done, ["erase group=missing"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_not_found") == true)
        await run(s, done, ["erase @missing"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_not_found") == true)

        // 6. Erase group=bird removes bird only; undo restores it unless blocked by a password field.
        await run(s, done, ["erase group=bird"])
        #expect(done.value.last?.1.ok == true && store.items.map(\.name) == ["other"])
        fields.value = [CGRect(x: headX1, y: 60, width: 100, height: 80)]
        await run(s, done, ["undo"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_secure_field") == true)
        #expect(store.items.map(\.name) == ["other"])
        fields.value = []
        await run(s, done, ["undo"])
        #expect(done.value.last?.1.ok == true && store.items.count == 3)

        // 7. User Esc clear prevents model undo from resurrecting user-cleared drawings.
        s.escapePressed()
        #expect(store.items.isEmpty)
        await run(s, done, ["undo"])
        #expect(done.value.last?.1.error?.hasPrefix("draw_undo_empty") == true)
        #expect(store.items.isEmpty)
    }
}

import Foundation
import Testing
@testable import FreefallCore

@Suite struct SafetyTests {
    @Test func sessionClockPlacesHostTimesOnItsOwnClock() throws {
        // ScreenCaptureKit's displayTime is in host ticks; the brain compares
        // it with a command's `at`, which is this clock.
        let start = DispatchTime.now().uptimeNanoseconds
        let clock = SessionClock(startNanos: start)
        #expect(clock.at(uptimeNanos: start + 1_500_000_000) == 1.5)
        #expect(clock.at(uptimeNanos: start - 1) == nil)
        let before = clock.now()
        let captured = try #require(clock.at(hostTicks: mach_absolute_time()))
        let after = clock.now()
        #expect(captured >= before - 0.001 && captured <= after + 0.001)
    }

    @Test func escapeTwiceWithinOneSecond() {
        var k = KillSwitch()
        let first = k.onEscape(at: 1.0)
        let second = k.onEscape(at: 1.8)
        #expect(!first)
        #expect(second)
        #expect(k.stopped)
        var k2 = KillSwitch()
        let a = k2.onEscape(at: 1.0)
        let b = k2.onEscape(at: 2.5)
        #expect(!a && !b)
        #expect(!k2.stopped)
    }

    /// Feed a sequence of inputs, return the decisions.
    func run(_ a: inout InputArbiter, _ events: [(ObservedInput, Bool)]) -> [InputArbiter.Decision] {
        events.map { a.observe($0.0, agentBusy: $0.1) }
    }

    @Test func arbiterIgnoresOwnTaggedEvents() {
        var a = InputArbiter()
        let d = run(&a, [(ObservedInput(kind: .mouseDown, userData: Freefall.eventTag, time: 1), true)])
        #expect(d == [.ignore])
        #expect(a.lastUserInput == nil)
    }

    @Test func arbiterInterruptsOnUserInputOnlyWhenBusy() {
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .keyDown, keyCode: 0, time: 1), false),
            (ObservedInput(kind: .keyDown, keyCode: 0, time: 2), true),
            (ObservedInput(kind: .mouseDown, time: 3), true),
            (ObservedInput(kind: .scroll, time: 4), true),
            (ObservedInput(kind: .keyUp, keyCode: 0, time: 5), true),
        ])
        #expect(d == [.ignore, .interrupt, .interrupt, .interrupt, .ignore])
        #expect(a.idleFor(now: 6) == 1)
    }

    // Karabiner-Elements posts untagged flagsChanged events that repeat the
    // current modifier state when the frontmost app changes (#371).
    @Test func flagsChangedWithoutAStateChangeDoesNotInterrupt() {
        let shift: UInt64 = 0x20000
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .flagsChanged, time: 1, flags: 0), true),
            (ObservedInput(kind: .flagsChanged, time: 1.1, flags: 0), true),
            (ObservedInput(kind: .flagsChanged, time: 2, flags: shift), false),
            (ObservedInput(kind: .flagsChanged, time: 3, flags: shift), true),
        ])
        #expect(d == [.ignore, .ignore, .ignore, .ignore])
        #expect(a.idleFor(now: 3) == 1)
        // A real key still takes over after the noise.
        #expect(a.observe(ObservedInput(kind: .keyDown, keyCode: 0, time: 4), agentBusy: true) == .interrupt)
    }

    @Test func realModifierPressOrReleaseStillTakesOver() {
        let shift: UInt64 = 0x20000, command: UInt64 = 0x100000
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .flagsChanged, time: 1, flags: shift), true),          // press shift
            (ObservedInput(kind: .flagsChanged, time: 2, flags: shift | command), true), // add command while holding shift
            (ObservedInput(kind: .flagsChanged, time: 3, flags: shift), true),          // release command
            (ObservedInput(kind: .flagsChanged, time: 4, flags: 0), true),              // release shift
        ])
        #expect(d == [.interrupt, .interrupt, .interrupt, .interrupt])
    }

    @Test func modifierHeldBeforeTheRunThenReleasedTakesOver() {
        let option: UInt64 = 0x80000
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 1, flags: option), agentBusy: false) == .ignore)
        // A remapper repeating the held state mid-run is not a takeover.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: option), agentBusy: true) == .ignore)
        // Letting go of the key is.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 3, flags: 0), agentBusy: true) == .interrupt)
    }

    @Test func ownTaggedModifierEventsDoNotMoveTheKnownState() {
        let command: UInt64 = 0x100000
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, userData: Freefall.eventTag, time: 1, flags: command), agentBusy: true) == .ignore)
        #expect(a.lastFlags == 0)
        // An untagged event that repeats the state before ours is still no change.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: 0), agentBusy: true) == .ignore)
        // The user pressing command is a change.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 3, flags: command), agentBusy: true) == .interrupt)
    }

    @Test func flagsChangedWithoutKnownStateStillInterrupts() {
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 1), agentBusy: true) == .interrupt)
    }

    @Test func releasingTalkModifierAfterEndAudioDoesNotInterrupt() {
        let control = Shortcut.Modifier.control.eventFlag
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 1, flags: control), agentBusy: false) == .ignore)
        a.ignoreRelease(of: Shortcut.defaultTalk.eventFlagsMask)
        // Releasing the talk shortcut's modifier right as Thinking starts does not cancel the task.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: 0), agentBusy: true) == .ignore)
        // Once released, a fresh press and release of the same modifier both interrupt normally.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 3, flags: control), agentBusy: true) == .interrupt)
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 4, flags: 0), agentBusy: true) == .interrupt)
    }

    @Test func releasingUnrelatedOrPressingNewModifierStillInterrupts() {
        let control = Shortcut.Modifier.control.eventFlag
        let command = Shortcut.Modifier.cmd.eventFlag
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 1, flags: control | command), agentBusy: false) == .ignore)
        a.ignoreRelease(of: control)
        // Releasing a modifier that was not part of the talk shortcut still interrupts.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: control), agentBusy: true) == .interrupt)

        var b = InputArbiter()
        #expect(b.observe(ObservedInput(kind: .flagsChanged, time: 1, flags: control), agentBusy: false) == .ignore)
        b.ignoreRelease(of: control)
        // Pressing a new modifier while still holding the talk modifier interrupts and clears the ignore mask.
        #expect(b.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: control | command), agentBusy: true) == .interrupt)
        #expect(b.observe(ObservedInput(kind: .flagsChanged, time: 3, flags: command), agentBusy: true) == .interrupt)
    }

    @Test func smallMouseJitterDoesNotInterrupt() {
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .mouseMove, time: 1.0), true),
            (ObservedInput(kind: .mouseMove, time: 1.5), true),
            (ObservedInput(kind: .mouseMove, time: 1.55), true),
            (ObservedInput(kind: .mouseMove, time: 1.6), true),
        ])
        #expect(d == [.ignore, .ignore, .ignore, .interrupt])
    }

    @Test func standardIgnoresMicroMovesUnder28PointsAndInterruptsAt28() {
        #expect(PointerTolerance.sensitive.minTravel == 0)
        #expect(PointerTolerance.standard.minTravel == 28)
        #expect(PointerTolerance.assistive.minTravel == 48)
        #expect(InputArbiter().minTravel == 28)

        var micro = InputArbiter(tolerance: .standard)
        let small = run(&micro, [
            (ObservedInput(kind: .mouseMove, time: 1.0, x: 100, y: 100), true),
            (ObservedInput(kind: .mouseMove, time: 1.05, x: 112, y: 100), true),
            (ObservedInput(kind: .mouseMove, time: 1.10, x: 127.9, y: 100), true),
        ])
        #expect(small == [.ignore, .ignore, .ignore])

        var real = InputArbiter(tolerance: .standard)
        let big = run(&real, [
            (ObservedInput(kind: .mouseMove, time: 1.0, x: 100, y: 100), true),
            (ObservedInput(kind: .mouseMove, time: 1.05, x: 114, y: 100), true),
            (ObservedInput(kind: .mouseMove, time: 1.10, x: 128, y: 100), true),
        ])
        #expect(big == [.ignore, .ignore, .interrupt])

        var diag = InputArbiter(tolerance: .standard)
        let diagonal = run(&diag, [
            (ObservedInput(kind: .mouseMove, time: 1.0, x: 0, y: 0), true),
            (ObservedInput(kind: .mouseMove, time: 1.05, x: 10, y: 10), true),
            (ObservedInput(kind: .mouseMove, time: 1.10, x: 20, y: 21), true),  // hypot(20, 21) = 29 >= 28
        ])
        #expect(diagonal == [.ignore, .ignore, .interrupt])
    }

    @Test func resetMotionClearsMovesAndSuppressesOnlyMouseMovesDuringGrace() {
        var a = InputArbiter(tolerance: .standard)
        _ = a.observe(ObservedInput(kind: .mouseMove, time: 1.0, x: 0, y: 0), agentBusy: true)
        _ = a.observe(ObservedInput(kind: .mouseMove, time: 1.05, x: 20, y: 0), agentBusy: true)
        a.resetMotion(graceUntil: 2.0)

        // Even large pointer travel is ignored during the grace window.
        let suppressed = run(&a, [
            (ObservedInput(kind: .mouseMove, time: 1.1, x: 0, y: 0), true),
            (ObservedInput(kind: .mouseMove, time: 1.2, x: 100, y: 0), true),
            (ObservedInput(kind: .mouseMove, time: 1.3, x: 250, y: 0), true),
        ])
        #expect(suppressed == [.ignore, .ignore, .ignore])
        #expect(a.lastUserInput == 1.05)  // suppressed moves during grace did not advance lastUserInput

        // Clicks, keys, scrolls, drags, and Esc/Esc-Esc still act immediately.
        #expect(a.observe(ObservedInput(kind: .mouseDown, time: 1.4, x: 10, y: 10), agentBusy: true) == .interrupt)
        #expect(a.observe(ObservedInput(kind: .keyDown, keyCode: 0, time: 1.45), agentBusy: true) == .interrupt)
        #expect(a.observe(ObservedInput(kind: .scroll, time: 1.5), agentBusy: true) == .interrupt)
        #expect(a.observe(ObservedInput(kind: .mouseDrag, time: 1.55, x: 10, y: 10), agentBusy: true) == .interrupt)
        let esc = Keys.escapeKeyCode
        #expect(a.observe(ObservedInput(kind: .keyDown, keyCode: esc, time: 1.6), agentBusy: true) == .interrupt)
        #expect(a.observe(ObservedInput(kind: .keyDown, keyCode: esc, time: 1.8), agentBusy: true) == .killAll)

        // After graceUntil expires, real travel interrupts again.
        let after = run(&a, [
            (ObservedInput(kind: .mouseMove, time: 2.0, x: 0, y: 0), true),
            (ObservedInput(kind: .mouseMove, time: 2.05, x: 15, y: 0), true),
            (ObservedInput(kind: .mouseMove, time: 2.1, x: 35, y: 0), true),
        ])
        #expect(after == [.ignore, .ignore, .interrupt])

        // Default resetMotion() clears buffered moves without suppressing future moves.
        var b = InputArbiter(tolerance: .standard)
        _ = b.observe(ObservedInput(kind: .mouseMove, time: 1.0, x: 0, y: 0), agentBusy: true)
        _ = b.observe(ObservedInput(kind: .mouseMove, time: 1.05, x: 20, y: 0), agentBusy: true)
        b.resetMotion()
        #expect(b.observe(ObservedInput(kind: .mouseMove, time: 1.1, x: 60, y: 0), agentBusy: true) == .ignore)
    }

    @Test func escapeTwiceKillsEvenWhenIdle() {
        var a = InputArbiter()
        let esc = Keys.escapeKeyCode
        let d = run(&a, [
            (ObservedInput(kind: .keyDown, keyCode: esc, time: 1.0), false),
            (ObservedInput(kind: .keyDown, keyCode: esc, time: 1.4), false),
        ])
        #expect(d == [.ignore, .killAll])
    }

    @Test func staleTargets() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: nil)
        h.record(seq: 2, ts: 1.0, changedRect: [0, 0, 100, 100])
        // young command: never stale
        #expect(!h.isStale(seq: 1, now: 1.0))
        // old, and the screen changed since: stale
        #expect(h.isStale(seq: 1, now: 2.0))
        // old, but the change is far from the target: still fresh
        #expect(!h.isStale(seq: 1, now: 2.0, point: (900, 700)))
        #expect(h.isStale(seq: 1, now: 2.0, point: (120, 120)))
        // newest frame, nothing changed since
        #expect(!h.isStale(seq: 2, now: 9.0))
        // unknown seq or none: keep
        #expect(!h.isStale(seq: 99, now: 9.0))
        #expect(!h.isStale(seq: nil, now: 9.0))
    }

    /// A model that thinks for half a minute at four frames a second: a click
    /// on something that changed since is still refused.
    @Test func aLongTurnDoesNotOutliveItsFrame() {
        var h = FrameHistory()
        h.record(seq: 1, ts: 0, changedRect: [])
        h.record(seq: 2, ts: 0.25, changedRect: [100, 100, 50, 50])
        for i in 3...120 { h.record(seq: UInt32(i), ts: Double(i) / 4, changedRect: []) }
        #expect(h.isStale(seq: 1, now: 30, point: (120, 120)))
        #expect(!h.isStale(seq: 1, now: 30, point: (600, 600)))
    }

    /// A frame pushed out by newer ones cannot be compared with: refused. One
    /// never seen here (or none) is judged as before.
    @Test func aFrameNoLongerKeptIsStale() {
        var h = FrameHistory(capacity: 4)
        for i in 3...10 { h.record(seq: UInt32(i), ts: Double(i), changedRect: []) }
        #expect(h.isStale(seq: 6, now: 11, point: (120, 120)))
        #expect(!h.isStale(seq: 7, now: 11, point: (120, 120)))
        #expect(!h.isStale(seq: 99, now: 11, point: (120, 120)) && !h.isStale(seq: nil, now: 11))
        var young = FrameHistory(capacity: 4)
        young.record(seq: 3, ts: 3, changedRect: [])
        #expect(!young.isStale(seq: 1, now: 11, point: (120, 120)))
    }

    @Test func changesAlignedWithTheTargetKeepTheBoundingBoxGuard() {
        for rects in [
            [[620, 0, 40, 40], [620, 760, 40, 40]],  // column
            [[0, 352, 40, 40], [1240, 448, 40, 40]],  // row, including radius boundary
            [[0, 0, 40, 40], [1240, 760, 40, 40], [950, 400, 40, 40]],
            [[0, 0, 20, 20], [1200]],  // malformed detail
            [],  // incomplete detail for a nonempty change
        ] {
            var h = FrameHistory()
            h.record(seq: 1, ts: 0, changedRect: nil)
            h.record(seq: 2, ts: 1, changedRect: [0, 0, 1280, 800], changedRects: rects)
            #expect(h.isStale(seq: 1, now: 2, point: (640, 400)))
        }
    }

    @Test func farApartChangesStillMakeTheSpaceBetweenThemStale() {
        // The box around every change decides; separate areas never loosen it.
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: nil)
        h.record(seq: 2, ts: 1.0, changedRect: [0, 0, 1280, 800], changedRects: [[0, 0, 40, 40], [1240, 760, 40, 40]])
        #expect(h.isStale(seq: 1, now: 2.0, point: (640, 400)))
        #expect(h.isStale(seq: 1, now: 2.0, point: (60, 60)))
        #expect(h.isStale(seq: 1, now: 2.0, point: (1220, 740)))
        #expect(h.isStale(seq: 1, now: 2.0))
    }

    @Test func withoutSeparateRectsTheBoundingBoxStillDecides() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: nil)
        h.record(seq: 2, ts: 1.0, changedRect: [0, 0, 1280, 800])
        #expect(h.isStale(seq: 1, now: 2.0, point: (640, 400)))
    }

    @Test func heartbeatsNeverMakeACommandStale() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: [0, 0, 872, 576])
        h.record(seq: 2, ts: 1.0, changedRect: [])  // heartbeat: same picture
        h.record(seq: 3, ts: 2.0, changedRect: [])
        #expect(!h.isStale(seq: 1, now: 3.0, point: (100, 100)))
        h.record(seq: 4, ts: 2.5, changedRect: nil)  // unknown region still counts
        #expect(h.isStale(seq: 1, now: 3.0, point: (100, 100)))
    }
}

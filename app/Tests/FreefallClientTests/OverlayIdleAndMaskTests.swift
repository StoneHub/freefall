import ApplicationServices
import Combine
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct OverlayIdleAndMaskTests {
    typealias Read<T> = SecureFieldMask.AXRead<T>

    // MARK: - 1. BuddyModel.needsAnimationFrame & idle pose suppression

    @Test func visuallyIdleModelSkipsPublishingPose() {
        let model = BuddyModel()
        model.visible = false
        model.followPointer = false
        var poseUpdates = 0
        let sub = model.$pose.dropFirst().sink { _ in poseUpdates += 1 }
        defer { sub.cancel() }

        #expect(!model.needsAnimationFrame)
        model.advance(pointer: CGPoint(x: 200, y: 200), now: 10.0)
        model.advance(pointer: CGPoint(x: 400, y: 400), now: 10.016)
        model.advance(pointer: CGPoint(x: 600, y: 600), now: 15.0)
        #expect(poseUpdates == 0)

        // Visible but not following pointer while idle is also visually idle.
        model.visible = true
        model.followPointer = false
        #expect(!model.needsAnimationFrame)
        model.advance(pointer: CGPoint(x: 800, y: 800), now: 16.0)
        #expect(poseUpdates == 0)
    }

    @Test func needsAnimationFrameTurnsTrueForEveryActiveCondition() {
        // Base idle state (hidden, not following pointer).
        let base = { () -> BuddyModel in
            let m = BuddyModel()
            m.clock = { 10.0 }
            m.visible = false
            m.followPointer = false
            return m
        }
        #expect(!base().needsAnimationFrame)

        // State != .idle
        let thinking = base()
        thinking.set(state: .thinking)
        #expect(thinking.needsAnimationFrame)

        // Pending auto-reset state
        let done = base()
        done.set(state: .done)
        #expect(done.needsAnimationFrame)

        // Visible + followPointer
        let following = base()
        following.visible = true
        following.followPointer = true
        #expect(following.needsAnimationFrame)

        // Bubble
        let bubble = base()
        bubble.say("hi")
        #expect(bubble.needsAnimationFrame)

        // Confirm
        let confirm = base()
        confirm.requestConfirm(id: "c1", summary: "Click", countdown: 5)
        #expect(confirm.needsAnimationFrame)

        // Flight
        let flight = base()
        flight.fly(to: CGPoint(x: 500, y: 500))
        #expect(flight.needsAnimationFrame)

        // Preview
        let preview = base()
        preview.preview(to: CGPoint(x: 300, y: 300))
        #expect(preview.needsAnimationFrame)

        // Ink
        let ink = base()
        ink.draw(BuddyModel.Ink(shape: "circle", rect: CGRect(x: 10, y: 10, width: 40, height: 40),
                                color: .blue, until: 20.0))
        #expect(ink.needsAnimationFrame)

        // Trace path
        let trace = base()
        trace.trace([CGPoint(x: 10, y: 10), CGPoint(x: 100, y: 100)], duration: 0.5)
        #expect(trace.needsAnimationFrame)

        // Ripple
        let ripple = base()
        ripple.clickRipple(at: CGPoint(x: 50, y: 50))
        #expect(ripple.needsAnimationFrame)

        // Active pose publishes immediately once woken.
        var poseUpdates = 0
        let sub = thinking.$pose.dropFirst().sink { _ in poseUpdates += 1 }
        defer { sub.cancel() }
        thinking.advance(pointer: .zero, now: 10.1)
        #expect(poseUpdates == 1)
    }

    @Test func transitioningBackToIdleSettlesPoseOnceThenStops() {
        let model = BuddyModel()
        model.clock = { 10.0 }
        model.visible = true
        model.followPointer = true
        // Advance past the 2 s breathing delay so breath becomes non-zero.
        model.advance(pointer: .zero, now: 13.0)
        if !Theme.Motion.reduce {
            #expect(model.pose.breath > 0)
        }

        // Disable followPointer while idle: settles once to breath == 0, then stops.
        model.followPointer = false
        #expect(!model.needsAnimationFrame)
        var updates = 0
        let sub = model.$pose.dropFirst().sink { _ in updates += 1 }
        defer { sub.cancel() }

        model.advance(pointer: .zero, now: 13.016)
        #expect(model.pose.breath == 0)
        let afterSettle = updates
        model.advance(pointer: .zero, now: 13.032)
        model.advance(pointer: .zero, now: 14.0)
        #expect(updates == afterSettle)
    }

    // MARK: - 2. Multi-display pillRect isolation

    @Test func inactiveDisplayNeverWipesActiveDisplaysPillRect() {
        let model = BuddyModel()
        model.set(state: .thinking)
        let activeRect = CGRect(x: 100, y: 200, width: 120, height: 30)

        // Display 1 reports the active pill; display 2 reports none.
        model.setPillRect(activeRect, on: 1)
        model.setPillRect(nil, on: 2)
        #expect(model.pillRect == activeRect)
        #expect(OverlayController.activePillRect(for: model) == activeRect.insetBy(dx: -2, dy: -2))

        // Display 2 emitting an empty rect still cannot clear display 1.
        model.setPillRect(.zero, on: 2)
        #expect(model.pillRect == activeRect)

        // Buddy moves from display 1 to display 2.
        let secondRect = CGRect(x: 1800, y: 300, width: 120, height: 30)
        model.setPillRect(nil, on: 1)
        model.setPillRect(secondRect, on: 2)
        #expect(model.pillRect == secondRect)

        // Clearing on display reconfigure wipes all per-display rects.
        model.clearPillRects()
        #expect(model.pillRect == nil)
    }

    // MARK: - 3. Unfocused web password field masking vs fail-closed holds

    final class FakeAX: @unchecked Sendable {
        var role: [Int: Read<String>] = [:]
        var subrole: [Int: Read<String>] = [:]
        var frame: [Int: Read<CGRect>] = [:]
        var focused: [Int: Read<Int>] = [:]
        var caret: [Int: Read<Int>] = [:]
        var kids: [Int: Read<[Int]>] = [:]
        var search: [Int: Read<[Int]>] = [:]
        var clock = 0.0

        var ops: SecureFieldMask.AXOps<Int> {
            SecureFieldMask.AXOps<Int>(
                focusedApp: { .value(1) },
                app: { Int($0) },
                setTimeout: { _ in },
                focused: { self.focused[$0] ?? .absent },
                role: { self.role[$0] ?? .absent },
                subrole: { self.subrole[$0] ?? .absent },
                frame: { self.frame[$0] ?? .absent },
                caret: { self.caret[$0] ?? .absent },
                parent: { _ in .absent },
                childCount: { _ in .value(1) },
                same: { $0 == $1 },
                identity: { $0 },
                onPage: { _ in },
                emptyPage: { _ in },
                children: { self.kids[$0] ?? .value([]) },
                search: { self.search[$0] ?? .absent },
                now: { self.clock })
        }

        func field(_ id: Int, secure: Bool, frame f: Read<CGRect>) {
            role[id] = .value("AXTextField")
            subrole[id] = .value(secure ? "AXSecureTextField" : "")
            frame[id] = f
        }
    }

    @Test func unfocusedWebPasswordFieldsWithValidBoundsAreMaskedInsteadOfHeld() {
        let pw1 = CGRect(x: 120, y: 240, width: 220, height: 32)
        let pw2 = CGRect(x: 120, y: 300, width: 220, height: 32)
        let t = FakeAX()
        t.field(10, secure: false, frame: .value(CGRect(x: 120, y: 180, width: 220, height: 32)))
        t.field(11, secure: true, frame: .value(pw1))
        t.field(12, secure: true, frame: .value(pw2))
        t.search[2] = .value([10, 11, 12])

        // Search path returns both password rects for black-box masking.
        #expect(SecureFieldMask.checkPage(2, t.ops) == .masked([pw1, pw2]))

        // Tree-walk fallback (no search support) returns both password rects too (LIFO stack order).
        t.search[2] = .absent
        t.kids[2] = .value([10, 11, 12])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .masked([pw2, pw1]))

        // End-to-end verdict returns .mask including the page password rects and app scan rects.
        let m = SecureFieldMask()
        var now = 0.0
        var queued: [() -> Void] = []
        let appField = CGRect(x: 10, y: 20, width: 30, height: 12)
        m.now = { now }
        m.trusted = { true }
        m.background = { queued.append($0) }
        m.focused = { _ in .webArea(page: 2) }
        m.scan = { _ in .init(rects: [appField]) }
        m.checkPage = { _ in SecureFieldMask.checkPage(2, t.ops) }

        #expect(m.verdict(.app(42)) == .hold(.webFieldUnknown))
        while !queued.isEmpty { queued.removeFirst()() }
        #expect(m.verdict(.app(42)) == .mask([pw2, pw1, appField]))

        // Cached for pageTTL (3.0 s): still masking at 2.5 s without re-check finishing, holds after 3.1 s.
        now = 2.5
        #expect(m.verdict(.app(42)) == .mask([pw2, pw1, appField]))
        queued.removeAll()
        now = 3.1
        #expect(m.verdict(.app(42)) == .hold(.webFieldUnknown))
    }

    @Test(arguments: [
        Read<CGRect>.absent,
        .failed(.cannotComplete),
        .value(CGRect(x: 10, y: 20, width: 0, height: 24)),
        .value(CGRect(x: 10, y: 20, width: 100, height: -5)),
        .value(CGRect(x: CGFloat.nan, y: 20, width: 100, height: 24)),
        .value(CGRect(x: 10, y: CGFloat.infinity, width: 100, height: 24)),
    ])
    func unreadableOrInvalidWebPasswordBoundsFailClosed(badFrame: Read<CGRect>) {
        let valid = CGRect(x: 120, y: 240, width: 220, height: 32)
        let t = FakeAX()
        t.field(11, secure: true, frame: .value(valid))
        t.field(12, secure: true, frame: badFrame)
        t.search[2] = .value([11, 12])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .found)

        // Same fail-closed behavior in the tree-walk path.
        t.search[2] = .absent
        t.kids[2] = .value([11, 12])
        #expect(SecureFieldMask.checkPage(2, t.ops) == .found)
    }

    @Test func invalidCachedMaskedRectsHoldFailClosed() {
        let m = SecureFieldMask()
        var queued: [() -> Void] = []
        m.now = { 0.0 }
        m.trusted = { true }
        m.background = { queued.append($0) }
        m.focused = { _ in .webArea(page: 7) }
        m.scan = { _ in .init(rects: []) }
        m.checkPage = { _ in .masked([CGRect(x: 10, y: 10, width: 0, height: 20)]) }

        _ = m.verdict(.app(42))
        while !queued.isEmpty { queued.removeFirst()() }
        #expect(m.verdict(.app(42)) == .hold(.webFieldUnknown))

        // Empty masked list also fails closed.
        m.checkPage = { _ in .masked([]) }
        let m2 = SecureFieldMask()
        var q2: [() -> Void] = []
        m2.now = { 0.0 }
        m2.trusted = { true }
        m2.background = { q2.append($0) }
        m2.focused = { _ in .webArea(page: 8) }
        m2.scan = { _ in .init(rects: []) }
        m2.checkPage = { _ in .masked([]) }
        _ = m2.verdict(.app(42))
        while !q2.isEmpty { q2.removeFirst()() }
        #expect(m2.verdict(.app(42)) == .hold(.webFieldUnknown))
    }

    @Test func focusedWebPasswordFieldStillBypassesPageCheckAndMasksOrHolds() {
        let pw = CGRect(x: 50, y: 60, width: 200, height: 28)
        let t = FakeAX()
        t.focused[42] = .value(2)
        t.role[2] = .value("AXWebArea")
        t.focused[2] = .value(10)
        t.field(10, secure: true, frame: .value(pw))
        #expect(SecureFieldMask.focusedField(.app(42), t.ops) == .secure(pw))

        // Focused password field with unreadable bounds still holds as .noBounds.
        t.frame[10] = .absent
        #expect(SecureFieldMask.focusedField(.app(42), t.ops) == .noBounds)
    }

    @Test func scanCacheTTLIsTwoSecondsAndPageTTLIsThreeSeconds() {
        let m = SecureFieldMask()
        #expect(m.ttl == 2.0)
        #expect(m.pageTTL == 3.0)
    }
}

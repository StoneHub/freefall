import ApplicationServices
import Combine
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct OverlayIdleAndMaskTests {
    typealias Read<T> = SecureFieldMask.AXRead<T>

    // MARK: - A web password field that is not known to be focused holds the screen

    final class FakeAX: @unchecked Sendable {
        var role: [Int: Read<String>] = [:]
        var subrole: [Int: Read<String>] = [:]
        var frame: [Int: Read<CGRect>] = [:]
        var focused: [Int: Read<Int>] = [:]
        var caret: [Int: Read<Int>] = [:]
        var kids: [Int: Read<[Int]>] = [:]
        var search: [Int: Read<[Int]>] = [:]
        var window: [Int: Read<Int>] = [:]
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
                now: { self.clock },
                window: { self.window[$0] ?? .absent })
        }

        func field(_ id: Int, secure: Bool, frame f: Read<CGRect>) {
            role[id] = .value("AXTextField")
            subrole[id] = .value(secure ? "AXSecureTextField" : "")
            frame[id] = f
        }
    }

    @Test func anUnfocusedWebPasswordFieldHoldsTheScreen() {
        let win = CGRect(x: 0, y: 0, width: 1200, height: 800)
        let page = CGRect(x: 0, y: 80, width: 1200, height: 720)
        let pw = CGRect(x: 120, y: 240, width: 220, height: 32)
        let t = FakeAX()
        t.window[2] = .value(99)
        t.frame[99] = .value(win)
        t.frame[2] = .value(page)
        t.field(10, secure: false, frame: .value(CGRect(x: 120, y: 180, width: 220, height: 32)))
        t.field(11, secure: true, frame: .value(pw))
        t.search[2] = .value([10, 11])
        let expected = SecureFieldMask.PageCheck.found(.init(window: win, page: page, scroll: [], fields: [pw]))
        #expect(SecureFieldMask.checkPage(2, t.ops) == expected)
        t.search[2] = .absent  // the tree walk, without search support
        t.kids[2] = .value([10, 11])
        #expect(SecureFieldMask.checkPage(2, t.ops) == expected)

        // Readable bounds are not enough: the page would not say where focus is.
        let m = SecureFieldMask()
        var queued: [() -> Void] = []
        m.now = { 0.0 }
        m.trusted = { true }
        m.background = { queued.append($0) }
        m.focused = { _ in .webArea(page: 2) }
        m.scan = { _ in .init(rects: []) }
        m.checkPage = { _ in SecureFieldMask.checkPage(2, t.ops) }
        #expect(m.verdict(.app(42)) == .hold(.webFieldUnknown))
        while !queued.isEmpty { queued.removeFirst()() }
        #expect(m.verdict(.app(42)) == .hold(.webFieldUnknown))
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

    @Test func scansAndPageChecksAreRedoneOften() {
        let m = SecureFieldMask()
        #expect(m.ttl == 0.5)
        #expect(m.pageTTL == 1.0)
    }
}

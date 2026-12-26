import Foundation
import Testing
@testable import FreefallClient

@MainActor @Suite struct LatestRefreshTests {
    final class Panels: @unchecked Sendable { var now = 1, applied: [Int] = [], under = 0, most = 0, short = 0 }

    func done(_ r: LatestRefresh) async { for _ in 0..<200 where r.running { try? await Task.sleep(nanoseconds: 10_000_000) } }

    /// A display change rebuilds the drawing panels, then the buddy's: two
    /// requests, the second while the first is still listing windows.
    @Test func theNewestPanelsWinWhenTwoRebuildsFollowEachOther() async {
        let p = Panels()
        let r = LatestRefresh { @MainActor in
            let seen = p.now
            p.under += 1; p.most = max(p.most, p.under)
            try? await Task.sleep(nanoseconds: seen == 1 ? 80_000_000 : 5_000_000)  // the older listing is slower
            p.applied.append(seen)
            p.under -= 1
            return true
        }
        r.request()
        try? await Task.sleep(nanoseconds: 20_000_000)
        p.now = 2
        r.request()
        await done(r)
        #expect(p.applied == [1, 2] && p.most == 1)
    }

    @Test func aPanelNotListedYetIsTriedAgainUntilItIs() async {
        for short in [2, 9] {  // within the quick tries, and long after them
            let p = Panels()
            p.short = short
            let r = LatestRefresh(pause: 0.01, slowly: 0.03) { @MainActor in p.applied.append(p.now); p.short -= 1; return p.short < 0 }
            r.request()
            await done(r)
            #expect(p.applied.count == short + 1 && !r.running)
        }
    }

    @Test func aNewPanelDoesNotWaitForTheNextSlowTry() async {
        let p = Panels()
        p.short = 99
        let r = LatestRefresh(pause: 0.01, retries: 1, slowly: 60) { @MainActor in p.applied.append(p.now); return p.short == 0 }
        r.request()
        for _ in 0..<200 where p.applied.count < 2 { try? await Task.sleep(nanoseconds: 10_000_000) }
        p.now = 2; p.short = 0
        r.request()
        await done(r)
        #expect(p.applied == [1, 1, 2] && !r.running)
    }
}

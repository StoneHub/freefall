import AppKit
import Testing
@testable import FreefallApp

/// Closing the command box gives the keyboard back to the app the user came from.
@MainActor @Test func focusGoesBackToTheAppBeforeAndHidesOnlyIfThatFails() async throws {
    let other = try #require(NSWorkspace.shared.runningApplications.first {
        $0.processIdentifier != ProcessInfo.processInfo.processIdentifier && !$0.isTerminated
    })
    for works in [true, false] {
        let f = FocusReturn()
        var active = true, forward: [pid_t] = [], hides = 0
        f.fallbackDelay = 0.02
        f.isActive = { active }
        f.bringForward = { forward.append($0.processIdentifier); if works { active = false } }
        f.hideApp = { hides += 1; active = false }
        f.note(other)
        f.note(NSRunningApplication.current)  // never itself
        f.giveBack()
        #expect(forward == [other.processIdentifier])
        try await Task.sleep(for: .milliseconds(120))
        #expect(hides == (works ? 0 : 1))
        f.giveBack()  // not in front any more: nothing to give back
        #expect(forward.count == 1)
    }
}

@MainActor @Test func openingTheCommandBoxAgainCancelsAPendingHide() async throws {
    let f = FocusReturn()
    var hides = 0
    f.fallbackDelay = 0.02
    f.isActive = { true }
    f.bringForward = { _ in }
    f.hideApp = { hides += 1 }
    f.giveBack()
    f.cancel()
    try await Task.sleep(for: .milliseconds(120))
    #expect(hides == 0)
}

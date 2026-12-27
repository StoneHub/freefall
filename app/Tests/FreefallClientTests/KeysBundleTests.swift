import AppKit
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// client.state names the app key lines go to (`keys_bundle`), so the brain
/// counts a focus report only when it was read in that app: in Background
/// mode the target may be behind another app, with no frontmost_bundle.
@Suite struct KeysBundleTests {
    @Test func theKeysBundleIsTheBundleIdOrNothing() {
        #expect(ClientSession.keysBundle("com.apple.Notes") == "com.apple.Notes")
        #expect(ClientSession.keysBundle(nil) == nil)
        #expect(ClientSession.keysBundle("") == nil)
        #expect(ClientSession.keysBundle(String(repeating: "a", count: 256)) == nil)
    }

    @Test func clientStateEncodesTheKeysBundle() throws {
        var state = ClientState(held: [], frontmostApp: "Safari", pointerX: 0, pointerY: 0,
                                axFocus: (role: "AXTextArea", title: "Body"), focusBundle: "com.apple.Notes")
        state.keys_bundle = "com.apple.Notes"
        let obj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(state)) as? [String: Any]
        #expect(obj?["keys_bundle"] as? String == "com.apple.Notes")
        #expect((obj?["ax_focus"] as? [String: Any])?["bundle"] as? String == "com.apple.Notes")
        #expect(obj?["frontmost_bundle"] == nil)  // the target is behind: keys do not go to the app in front
    }

    /// In Drive keys go to the app in front. The app an element line last
    /// acted in (`lastPID`) says nothing about them once another one is in
    /// front; in Background it does.
    @Test func inDriveAReportNamesTheAppInFront() {
        for (mode, keys) in [(InputMode.drive, pid_t(20)), (.background, 10)] {
            let e = Executor(mode: mode)
            e.lastPID = 10  // press #3 there
            e.frontmostPID = { 20 }  // then `open` brought another app forward
            #expect(e.keysPIDNow() == keys)
        }
        let own = Executor(mode: .drive)
        own.lastPID = 10
        own.frontmostPID = { ProcessInfo.processInfo.processIdentifier }
        #expect(own.keysPIDNow() == nil)  // never Freefall, and never the app before it
        own.frontmostPID = { nil }
        #expect(own.keysPIDNow() == nil)
    }
}

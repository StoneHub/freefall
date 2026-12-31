import AppKit
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Whole-screen Drive posts to the system, so a click lands on whatever window
/// is on top and keys go to whatever has the keyboard. Freefall's own command
/// box or pill once took both, and every command still came back "ok".
@Suite struct OwnWindowsInTheWayTests {
    let mapping = Mapping(shotW: 1000, shotH: 800, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1))

    func executor(_ poster: RecordingPoster, target: String? = nil) -> Executor {
        let x = Executor(mode: .drive, targetApp: target, poster: poster)
        x.ownWindowWait = 0.05
        x.pointerLocation = { (0, 0) }
        x.frontmostPID = { 4242 }
        x.ownWindowAt = { _ in false }
        x.ownWindowHasKeys = { false }
        x.readFocus = { _ in .element(FocusedInput(role: "AXTextField", editable: true, name: "Field")) }
        x.typesIntoSecureField = { false }
        x.overlayYield = OverlayYield()
        return x
    }

    @Test func aClickUnderFreefallsWindowWaitsForItToGo() {
        let poster = RecordingPoster()
        let x = executor(poster)
        var covered = true, asked = 0
        x.ownWindowAt = { p in covered && abs(p.x - 100) < 2 && abs(p.y - 200) < 2 }
        x.clearOwnWindows = { asked += 1; covered = false }
        let out = x.execute(.click(x: 100, y: 200, button: .left, count: 1), mapping: mapping)
        #expect(out.ok && out.via == "hid-events")
        #expect(asked == 1)
        #expect(!poster.log.isEmpty)
    }

    @Test func aClickIsRefusedWhenTheWindowStays() {
        let poster = RecordingPoster()
        let x = executor(poster)
        x.ownWindowAt = { _ in true }
        let out = x.execute(.click(x: 100, y: 200, button: .left, count: 1), mapping: mapping)
        #expect(!out.ok && out.error == "stale_target" && out.observed["detail"] == Executor.ownWindowPoint)
        #expect(poster.log.isEmpty)
    }

    @Test func aDragIsCheckedWhereItEnds() {
        let poster = RecordingPoster()
        let x = executor(poster)
        x.ownWindowAt = { abs($0.x - 300) < 2 && abs($0.y - 300) < 2 }
        let out = x.execute(.drag(x1: 100, y1: 100, x2: 300, y2: 300), mapping: mapping)
        #expect(!out.ok && poster.log.isEmpty)
    }

    @Test func keysWaitForTheKeyboardOrAreRefused() {
        let poster = RecordingPoster()
        let x = executor(poster)
        var ours = true
        x.ownWindowHasKeys = { ours }
        x.clearOwnWindows = { ours = false }
        #expect(x.execute(.type(text: "hello"), mapping: mapping).ok)
        #expect(!poster.log.isEmpty)

        let stuckPoster = RecordingPoster()
        let stuck = executor(stuckPoster)
        stuck.ownWindowHasKeys = { true }
        for cmd in [Command.type(text: "hello"), .press(keys: ["return"])] {
            let out = stuck.execute(cmd, mapping: mapping)
            #expect(!out.ok && out.error == "stale_target")
        }
        #expect(stuckPoster.log.isEmpty)
    }

    @Test func typingStopsWhenFreefallTakesTheKeyboardHalfWay() {
        let poster = RecordingPoster()
        let x = executor(poster)
        x.ownWindowHasKeys = { !poster.log.isEmpty }
        let out = x.execute(.type(text: String(repeating: "a long sentence ", count: 20)), mapping: mapping)
        #expect(!out.ok && out.error == Executor.freefallTookKeys)
        #expect(x.held.isEmpty)
    }

    @Test func aHeldButtonKeepsThePillAwayUntilItIsLetGo() {
        let x = executor(RecordingPoster())
        #expect(x.execute(.holdMouse(button: .left), mapping: mapping).ok)
        #expect(x.overlayYield.wanted)
        var now = 1e9
        x.overlayYield.now = { now }
        _ = x.releaseAll()  // Esc twice
        now += OverlayYield.tail + 0.01
        #expect(!x.overlayYield.wanted)
    }

    @Test func dryRunNeverAsksForAnything() {
        let x = Executor(mode: .dryRun, poster: RecordingPoster())
        var asked = 0
        x.ownWindowAt = { _ in true }
        x.ownWindowHasKeys = { true }
        x.clearOwnWindows = { asked += 1 }
        #expect(x.execute(.click(x: 100, y: 200, button: .left, count: 1), mapping: mapping).ok)
        #expect(x.execute(.type(text: "hello"), mapping: mapping).ok)
        #expect(asked == 0)
    }

    // MARK: which window is on top

    func row(_ n: Int, pid: pid_t, layer: Int = 0, _ r: CGRect, alpha: Double = 1) -> [String: Any] {
        [kCGWindowNumber as String: n, kCGWindowOwnerPID as String: Int(pid), kCGWindowLayer as String: layer, kCGWindowAlpha as String: alpha,
         kCGWindowBounds as String: ["X": r.minX, "Y": r.minY, "Width": r.width, "Height": r.height]]
    }

    @Test func onlyAnUncoveredWindowOfOursTakesTheClick() {
        let screen = CGRect(x: 0, y: 0, width: 1000, height: 800)
        let box = CGRect(x: 100, y: 100, width: 300, height: 250), p = CGPoint(x: 200, y: 200)
        func takes(_ rows: [[String: Any]], through: Set<Int> = []) -> Bool {
            Executor.ownWindowTakes(p, info: rows, own: 7, ownClickThrough: through, displays: [screen])
        }
        let app = row(1, pid: 9, screen)
        #expect(takes([row(2, pid: 7, layer: 3, box), app]))
        #expect(!takes([app, row(2, pid: 7, box)]))  // our Settings behind another app
        #expect(!takes([row(2, pid: 7, layer: 1000, screen), app], through: [2]))  // the overlay, letting clicks through
        #expect(takes([row(2, pid: 7, layer: 1000, screen), app]))  // the overlay while the pill takes clicks
        #expect(takes([row(3, pid: 8, layer: 25, screen), row(2, pid: 7, layer: 3, box), app]))  // below a screen HUD
        #expect(!takes([row(3, pid: 8, layer: 101, box), row(2, pid: 7, layer: 3, box), app]))  // below a menu
        #expect(!takes([row(2, pid: 7, layer: 3, box, alpha: 0), app]))
        #expect(!takes([row(2, pid: 7, layer: 3, CGRect(x: 500, y: 500, width: 10, height: 10)), app]))
    }

    // MARK: the pill gets out of the way

    @MainActor @Test func thePillLetsAnAgentClickThrough() {
        let model = BuddyModel()
        model.visible = true
        model.set(state: .working, text: "Working")
        let c = OverlayController(model: model)
        c.panels = NSScreen.screens.prefix(1).map { OverlayPanel(screen: $0, displayID: CGMainDisplayID()) }
        guard let panel = c.panels.first else { return }
        defer { OwnWindows.setTakingClicks([]); OwnWindows.set(panel.windowNumber, ignoresMouseEvents: false) }
        let yield = OverlayYield()
        var now = 100.0
        yield.now = { now }
        c.yield = yield
        c.pillYields = { false }  // other tests post Private Drive clicks meanwhile
        yield.setRunning(true)
        let here = Displays.pointer
        model.pillRect = CGRect(x: here.x - 2000, y: here.y - 2000, width: 4000, height: 4000)
        c.step()
        #expect(!panel.ignoresMouseEvents)  // the user can press Stop
        #expect(!yield.done)

        yield.begin()
        #expect(!yield.done)  // only once a whole step ran
        c.step()
        #expect(panel.ignoresMouseEvents)
        #expect(yield.done)

        yield.end()
        c.step()
        #expect(panel.ignoresMouseEvents)  // the posted click may still be on its way
        now += OverlayYield.tail + 0.01
        c.step()
        #expect(!panel.ignoresMouseEvents)
    }

    // MARK: open

    @Test func openFailsWhenTheAppNeverShowsUp() {
        let x = Executor(mode: .drive, poster: RecordingPoster())
        x.launchWait = 0.02
        x.openFrontmostWait = 0.02
        x.resolveOpen = { _ in .app(path: "/Applications/FakeApp.app") }
        x.performOpen = { _, _ in nil }
        x.runningPID = { _ in nil }
        let out = x.open("FakeApp")
        #expect(!out.ok && out.error == "open_not_frontmost: FakeApp did not come to front")
    }

    // MARK: the shared app has no window

    @Test func aSharedAppWithoutWindowsIsReported() throws {
        var s = ClientState(held: [], frontmostApp: nil, pointerX: 0, pointerY: 0)
        #expect(!String(decoding: try JSONEncoder().encode(s), as: UTF8.self).contains("shared_app_hidden"))
        s.shared_app_hidden = true
        #expect(String(decoding: try JSONEncoder().encode(s), as: UTF8.self).contains("\"shared_app_hidden\":true"))
    }
}

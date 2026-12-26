import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Instant commands and pointer tolerance on the client. Offline: nothing is
/// opened, posted or captured (`performOpen` is replaced).
@Suite struct InstantClientTests {
    final class Opens { var calls: [(OpenTarget, Bool)] = [] }

    func executor(_ mode: InputMode, target: String? = nil, opens: Opens) -> Executor {
        let e = Executor(mode: mode, targetApp: target)
        e.resolveOpen = { name in
            switch name.lowercased() {
            case "safari": return .app(path: "/Applications/Safari.app")
            case "fixtureapp": return .app(path: "/tmp/FixtureApp.app")
            case "downloads": return .folder(path: "/Homes/me/Downloads")
            default: return nil
            }
        }
        e.performOpen = { t, activate in
            opens.calls.append((t, activate))
            return nil
        }
        return e
    }

    @Test func webAndDraftUseOnlyTheWorkspace() throws {
        let opens = Opens()
        for (address, kind) in [("https://example.com", "url"), ("http://example.com/a", "url"),
                                ("mailto:a@example.com?subject=Hi%20there", "draft")] {
            let url = try #require(URL(string: address))
            let count = opens.calls.count
            let dry = executor(.dryRun, opens: opens).execute(.open(target: address), mapping: nil)
            #expect(dry.ok && dry.observed["open"] == kind && opens.calls.count == count)
            let guide = executor(.guide, opens: opens).execute(.open(target: address), mapping: nil)
            #expect(!guide.ok && opens.calls.count == count)
            let drive = executor(.drive, opens: opens)
            let result = drive.execute(.open(target: address), mapping: nil)
            #expect(result.ok && opens.calls.count == count + 1 && drive.postedCount == 0)
            #expect(opens.calls.last?.0 == .link(url: url, browser: nil))
            #expect(opens.calls.last?.1 == true)
        }
    }

    @Test func backgroundLinksRouteToTheHandlerWithoutActivatingIt() {
        let opens = Opens()
        let e = executor(.background, opens: opens)
        e.defaultHandler = { _ in URL(fileURLWithPath: "/Applications/Browser.app") }
        e.runningPID = { $0 == "/Applications/Browser.app" ? 4242 : nil }
        #expect(e.execute(.open(target: "https://example.com"), mapping: nil).ok)
        #expect(e.lastPID == 4242 && opens.calls.first?.1 == false)
    }

    /// The browser a link opened in is not in the running list yet, two copies
    /// of it run, or none is known: the next key waits, then is refused. It
    /// never falls through to the app in front.
    @Test(arguments: [URL(fileURLWithPath: "/Applications/Browser.app"), nil])
    func keysAfterABackgroundLinkNeverGoToTheAppInFront(handler: URL?) {
        let e = executor(.background, opens: Opens())
        e.defaultHandler = { _ in handler }
        if handler != nil { e.runningPID = { _ in nil } }
        e.frontmostPID = { 77 }
        e.launchWait = 0.1
        #expect(e.execute(.open(target: "https://example.com"), mapping: nil).ok)
        #expect(e.targetPID(at: nil) == nil && e.keysPIDNow() == nil)
        let refused = e.execute(.press(keys: ["7"]), mapping: nil)
        #expect(!refused.ok && refused.error == "no_target_app" && e.postedCount == 0)
    }

    /// Two copies of an app run. macOS names the one it opened; a path lookup
    /// finds the other, which is in front. Keys and Drive's wait use the first.
    @Test func theCopyMacOSOpenedCounts() {
        let named: pid_t = 400_008, inFront: pid_t = 400_007  // above any real process id
        for target in ["Safari", "https://example.com"] {
            let e = executor(.background, opens: Opens())
            e.defaultHandler = { _ in URL(fileURLWithPath: "/Applications/Safari.app") }
            e.performOpen = { [weak e] _, _ in e?.openedPID = named; return nil }
            e.runningPID = { _ in inFront }
            #expect(e.execute(.open(target: target), mapping: nil).ok && e.targetPID(at: nil) == named, "\(target)")
        }
        let drive = executor(.drive, opens: Opens())
        drive.performOpen = { [weak drive] _, _ in drive?.openedPID = named; return nil }
        drive.runningPID = { _ in inFront }
        drive.frontmostPID = { inFront }
        drive.openFrontmostWait = 0.05
        let out = drive.execute(.open(target: "Safari"), mapping: nil)
        #expect(!out.ok && out.error?.hasPrefix("open_not_frontmost") == true)
        drive.frontmostPID = { named }
        #expect(drive.execute(.open(target: "Safari"), mapping: nil).ok)
    }

    @Test func privateLinksRequireTheBoundBrowser() throws {
        let opens = Opens()
        let e = executor(.drive, target: "Test Browser", opens: opens)
        let url = try #require(URL(string: "https://example.com"))
        let command = Command.open(target: url.absoluteString)
        #expect(e.execute(command, mapping: nil).error == "off_target_app")
        let browser = URL(fileURLWithPath: "/Applications/Test Browser.app")
        e.targetBrowser = { browser }
        #expect(e.execute(.open(target: "mailto:a@example.com"), mapping: nil).error == "off_target_app")
        #expect(opens.calls.isEmpty)
        #expect(e.execute(command, mapping: nil).ok)
        #expect(opens.calls.first?.0 == .link(url: url, browser: browser))
    }

    @Test func invalidLinksNeverReachTheWorkspace() {
        let opens = Opens()
        let e = executor(.drive, opens: opens)
        for address in ["file:///tmp/test", "custom:hello", "ftp://example.com"] {
            #expect(e.execute(.open(target: address), mapping: nil).error == "open_scheme_refused")
        }
        for address in ["https:///missing", "http://user@example.com", "mailto:a@example.com?attach=example",
                        "mailto:a@example.com?subject=x%0Aheader", "https://example.com/%00"] {
            #expect(e.execute(.open(target: address), mapping: nil).error == "open_invalid_url")
        }
        #expect(opens.calls.isEmpty)
    }

    /// Release-lead check (#134): only http, https and mailto reach the
    /// workspace. Anything that names another handler, a file or a script is
    /// refused here too, whatever the brain sent, in every acting mode.
    @Test func mustDenySchemesNeverReachTheWorkspace() {
        let opens = Opens()
        let refused = [
            "file:///Applications/Calculator.app", "FILE:///etc/passwd", "javascript:alert(1)",
            "JavaScript:alert(document.cookie)", "data:text/html,hello", "vbscript:msgbox(1)",
            "ssh://user@example.org", "smb://server/share", "afp://server/share", "vnc://example.org",
            "tel:+15555550100", "facetime:someone@example.org",
            "x-apple.systempreferences:com.apple.preference.security", "itms-apps://apps.apple.com/app/id1",
            "vscode://file/tmp/run.sh", "shortcuts://run-shortcut?name=Anything", "terminal:ls",
        ]
        for mode in [InputMode.drive, .background] {
            let e = executor(mode, opens: opens)
            for address in refused {
                #expect(e.execute(.open(target: address), mapping: nil).error == "open_scheme_refused", "\(address)")
            }
            for address in ["mailto:a@example.org?cc=b@example.org", "mailto:a@example.org,b@example.org",
                            "https://example.org/%E2%80%AEfdp.exe", "https://user:secret@example.org"] {
                #expect(e.execute(.open(target: address), mapping: nil).error == "open_invalid_url", "\(address)")
            }
        }
        #expect(opens.calls.isEmpty)
    }

    @Test func openFollowsTheMode() {
        let opens = Opens()
        // Dry-run resolves and reports, opens nothing.
        var out = executor(.dryRun, opens: opens).execute(.open(target: "Safari"), mapping: nil)
        #expect(out.ok && out.via == "dry-run" && out.observed["open"] == "app" && out.planned.isEmpty)
        #expect(opens.calls.isEmpty)
        // Background opens without bringing it forward; drive brings it forward.
        out = executor(.background, opens: opens).execute(.open(target: "Safari"), mapping: nil)
        #expect(out.ok && out.via == "workspace")
        out = executor(.drive, opens: opens).execute(.open(target: "downloads"), mapping: nil)
        #expect(out.ok && out.observed["open"] == "folder")
        #expect(opens.calls.map(\.1) == [false, true])
        // Not found, in every mode, and no event is ever posted (Guide refuses
        // before it even looks the name up).
        for mode in InputMode.allCases {
            let e = executor(mode, opens: opens)
            let miss = e.execute(.open(target: "Nonexistent"), mapping: nil)
            #expect(!miss.ok && miss.error == (mode == .guide ? Executor.guideRefusal : "open_not_found") && e.postedCount == 0)
        }
        #expect(opens.calls.count == 2)
    }

    /// `activate` on a Background open (an open-only task, docs/PROTOCOL.md):
    /// an app or folder comes forward; a link never does, and the field means
    /// nothing in dry-run or Guide.
    @Test func backgroundActivateBringsOnlyAnAppOrFolderForward() {
        let opens = Opens()
        let e = executor(.background, opens: opens)
        e.defaultHandler = { _ in URL(fileURLWithPath: "/Applications/Browser.app") }
        #expect(e.execute(.open(target: "Safari"), mapping: nil, activate: true).ok)
        #expect(e.execute(.open(target: "downloads"), mapping: nil, activate: true).ok)
        #expect(e.execute(.open(target: "https://example.com"), mapping: nil, activate: true).ok)
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        #expect(opens.calls.map(\.1) == [true, true, false, false])
        let dry = executor(.dryRun, opens: opens).execute(.open(target: "Safari"), mapping: nil, activate: true)
        let guide = executor(.guide, opens: opens).execute(.open(target: "Safari"), mapping: nil, activate: true)
        #expect(dry.ok && !guide.ok && opens.calls.count == 4)
        // Private mode: off_target_app comes first, so only the shared app can come forward.
        let shared = executor(.background, target: "FixtureApp", opens: opens)
        #expect(shared.execute(.open(target: "Safari"), mapping: nil, activate: true).error == "off_target_app")
        #expect(shared.execute(.open(target: "downloads"), mapping: nil, activate: true).error == "off_target_app")
        #expect(opens.calls.count == 4)
        // The wire field decodes, and is absent by default.
        let wire = #"{"cmd_id":"c_000000000001","line":"open \"Safari\"","mode":"background","activate":true}"#
        let cmd = try? JSONDecoder().decode(WireCommand.self, from: Data(wire.utf8))
        #expect(cmd?.activate == true)
        #expect(WireCommand(cmdID: "c_1", line: "open \"Safari\"").activate == nil)
    }

    /// Background mode stopped on step 1 with `no_target_app`: `open "Safari"`
    /// opened it without bringing it forward, and the next key had nowhere to
    /// go. The app just opened now receives keys and typing.
    @Test func afterABackgroundOpenKeysGoToThatApp() {
        let opens = Opens()
        let e = executor(.background, opens: opens)
        e.runningPID = { $0 == "/Applications/Safari.app" ? 4242 : nil }
        #expect(e.lastPID == nil)
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        #expect(e.lastPID == 4242 && e.targetPID(at: nil) == 4242)
        // A folder opens in Finder and names no app to type into.
        #expect(e.execute(.open(target: "downloads"), mapping: nil).ok)
        #expect(e.lastPID == 4242)
        // An app not in the running list yet (still launching): keys wait for
        // it and never go to the app used before (see the test below).
        e.runningPID = { _ in nil }
        e.launchWait = 0.1
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok && e.lastPID == nil)
        #expect(e.launchingPath == "/Applications/Safari.app" && e.targetPID(at: nil) == nil)
        // Dry-run and drive never retarget this way.
        for mode in [InputMode.dryRun, .drive] {
            let other = executor(mode, opens: opens)
            other.runningPID = { _ in 4242 }
            other.frontmostPID = { 4242 }
            #expect(other.execute(.open(target: "Safari"), mapping: nil).ok && other.lastPID == nil)
        }
    }

    /// Public benchmark: "open calculator and add 2 and 2" typed into Finder.
    /// In Background, `open` launched Calculator without bringing it forward,
    /// and NSWorkspace's running list (updated on the main run loop) did not
    /// show it yet when the open returned, so the `type` that followed went to
    /// the app in front. Now the keys wait for the launched app; if it never
    /// shows up, they are refused, never sent to another app.
    @Test func keysAfterABackgroundLaunchWaitForThatApp() {
        let opens = Opens()
        let poster = RecordingPoster()
        let e = Executor(mode: .background, poster: poster)
        e.preferAX = false
        e.typesIntoSecureField = { false }  // not a password field (the stub pid cannot be read)
        e.resolveOpen = { _ in .app(path: "/System/Applications/Calculator.app") }
        e.performOpen = { t, activate in opens.calls.append((t, activate)); return nil }
        var looks = 0
        e.runningPID = { path in
            looks += 1
            return path == "/System/Applications/Calculator.app" && looks > 3 ? 4343 : nil
        }
        #expect(e.execute(.open(target: "Calculator"), mapping: nil).ok)
        #expect(opens.calls.first?.1 == false)  // Background: not brought forward
        #expect(e.lastPID == nil && e.launchingPath == "/System/Applications/Calculator.app")
        let typed = e.execute(.type(text: "2+2="), mapping: nil)
        #expect(typed.ok && typed.via == "pid-events")
        #expect(!poster.log.isEmpty && poster.log.allSatisfy { $0.1 == .process(4343) })
        #expect(e.lastPID == 4343 && e.launchingPath == nil)

        // Never shows up: nothing is typed anywhere.
        let never = Executor(mode: .background, poster: RecordingPoster())
        never.preferAX = false
        never.launchWait = 0.1
        never.resolveOpen = { _ in .app(path: "/System/Applications/Calculator.app") }
        never.performOpen = { _, _ in nil }
        never.runningPID = { _ in nil }
        #expect(never.execute(.open(target: "Calculator"), mapping: nil).ok)
        let refused = never.execute(.press(keys: ["7"]), mapping: nil)
        #expect(!refused.ok && refused.error == "no_target_app" && never.postedCount == 0)
    }

    /// Demo parity: "take a screenshot of just the board, now paste that under
    /// the poem". `copy X Y W H` puts the picture the brain cut from the frame
    /// on the clipboard; nothing else is posted.
    @Test func copyPutsThePictureOnTheClipboardOnlyWhenActing() {
        let png = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 1, 2, 3])
        #expect(CommandParser.parse("copy 10 20 300 200", width: 1280, height: 800)?.command == .copyRegion(x: 10, y: 20, w: 300, h: 200))
        for bad in ["copy 10 20 4 200", "copy 10 20", "copy 5000 20 300 200"] {
            #expect(CommandParser.parse(bad, width: 1280, height: 800)?.command == nil, "\(bad)")
        }
        let cmd = Command.copyRegion(x: 10, y: 20, w: 300, h: 200)
        #expect(cmd.isMutating && !cmd.isGuideSafe && !cmd.isShow && cmd.point == nil)
        for mode in InputMode.allCases {
            let e = Executor(mode: mode, targetApp: nil)
            var written: [Data] = []
            e.writeClipboard = { written.append($0); return true }
            let out = e.copyPicture(png)
            switch mode {
            case .guide:
                #expect(!out.ok && out.error == Executor.guideRefusal && written.isEmpty)
            case .dryRun:
                #expect(out.ok && out.via == "dry-run" && written.isEmpty)
            case .background, .drive:
                #expect(out.ok && out.via == "clipboard" && written == [png])
            }
            #expect(e.postedCount == 0)
            // No picture, or something that is not a PNG, never touches the clipboard.
            if mode != .guide {
                #expect(e.copyPicture(nil).error == "bad_command: copy came without a picture")
                #expect(e.copyPicture(Data("<html>".utf8)).error == "bad_command: copy came without a picture")
                #expect(e.execute(cmd, mapping: nil).ok == false)
            }
            #expect(written.count <= 1)
        }
        let failing = Executor(mode: .background, targetApp: nil)
        failing.writeClipboard = { _ in false }
        #expect(failing.copyPicture(png).error == "copy_failed")
        // The wire command carries the picture.
        let wire = try? JSONDecoder().decode(WireCommand.self, from: Data(#"{"cmd_id":"c_1","line":"copy 1 2 30 40","image":{"png":"iVBORw0KGgo=","width":30,"height":40}}"#.utf8))
        #expect(wire?.image?.png == "iVBORw0KGgo=" && wire?.image?.width == 30)
    }

    /// Safari's own shape: the path `open` resolves is a link to the folder the
    /// running app reports, by way of a second link.
    @Test func aRunningAppIsFoundThroughALinkToItsBundle() throws {
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent("open-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: dir) }
        let real = dir.appendingPathComponent("Volumes/App/Browser.app", isDirectory: true)
        try fm.createDirectory(at: real, withIntermediateDirectories: true)
        try fm.createDirectory(at: dir.appendingPathComponent("Volumes/App/Other.app"), withIntermediateDirectories: true)
        try fm.createSymbolicLink(atPath: dir.path + "/Cryptex", withDestinationPath: "Volumes/App")
        try fm.createSymbolicLink(atPath: dir.path + "/Browser.app", withDestinationPath: "Cryptex/Browser.app")
        for running in [real, URL(fileURLWithPath: real.path, isDirectory: false)] {
            #expect(Executor.isApp(running, at: dir.path + "/Browser.app"))
            #expect(Executor.isApp(running, at: real.path))
            #expect(!Executor.isApp(running, at: dir.path + "/Volumes/App/Other.app"))
        }
        #expect(!Executor.isApp(nil, at: real.path))
        let link = dir.path + "/Browser.app", other = dir.appendingPathComponent("Volumes/App/Other.app")
        #expect(Executor.pickPID(link, front: 9, [(other, 9), (real, 7)]) == 7)
        // Several copies: the one in front, and none when no copy is in front.
        #expect(Executor.pickPID(link, front: 8, [(real, 7), (real, 8), (other, 9)]) == 8)
        #expect(Executor.pickPID(link, front: 9, [(real, 7), (real, 8), (other, 9)]) == nil)
        #expect(Executor.pickPID(real.path, front: 9, [(real, 7), (real, 8), (other, 9)]) == nil)
        #expect(Executor.pickPID(real.path, front: 9, [(real, 7), (other, 9)]) == 7)
    }

    @Test func aTargetAppSessionOpensOnlyItsTarget() {
        let opens = Opens()
        let e = executor(.drive, target: "FixtureApp", opens: opens)
        e.runningPID = { _ in 4242 }  // it runs and comes forward
        e.frontmostPID = { 4242 }
        #expect(e.execute(.open(target: "Safari"), mapping: nil).error == "off_target_app")
        #expect(e.execute(.open(target: "downloads"), mapping: nil).error == "off_target_app")
        #expect(e.execute(.open(target: "FixtureApp"), mapping: nil).ok)
        #expect(opens.calls.count == 1)
    }

    @Test func instantLinesParseOnTheClient() {
        // The lines src/freefall/instant.py sends.
        for line in ["scroll 64 48 0 360", "press control+tab", "press control+shift+tab", "press cmd+=", "press cmd+-",
                     "press cmd+t", "click 20 20", "click 20 20 right", "double 20 20", "type \"hi\"", "open \"Safari\""] {
            #expect(CommandParser.parse(line, width: 128, height: 96)?.command != nil, "\(line)")
        }
        // Dry-run plans the scroll as OS events without posting any.
        let e = Executor(mode: .dryRun)
        let m = Mapping(shotW: 128, shotH: 96, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 128, heightPt: 96, scale: 1))
        let t0 = Date()
        let out = e.execute(CommandParser.parse("scroll 64 48 0 360")!.command!, mapping: m)
        #expect(out.ok && out.planned.contains { $0.kind == .scroll && $0.dy == -9 })
        #expect(Date().timeIntervalSince(t0) < 0.05)
    }

    @Test func takeoverUsesTheToleranceInDriveAndDryRunOnly() {
        var c = SessionConfig()
        #expect(c.pointerTolerance == .standard && c.takeoverTolerance == .standard)
        c.pointerTolerance = .assistive
        for (mode, want) in [(InputMode.drive, PointerTolerance.assistive), (.dryRun, .assistive), (.background, .standard)] {
            c.mode = mode
            #expect(c.takeoverTolerance == want)
        }
        let tap = UserInputTap(clock: SessionClock())
        tap.agentBusy = { true }
        tap.tolerance = .assistive
        #expect(tap.arbiter.minTravel == 48 && tap.arbiter.moveWindow == 0.5)
        tap.tolerance = .standard
        #expect(tap.arbiter.minTravel == 28 && tap.arbiter.moveWindow == 0.25 && tap.arbiter.moveThreshold == 3)
    }

    @Test func tapReadsThePointerLocation() {
        // A synthetic CGEvent, never posted.
        let ev = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: CGPoint(x: 120, y: 80), mouseButton: .left)!
        let o = UserInputTap.observe(.mouseMoved, ev, time: 1)
        #expect(o?.kind == .mouseMove && o?.x == 120 && o?.y == 80)
        let key = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true)!
        #expect(UserInputTap.observe(.keyDown, key, time: 1)?.x == nil)
    }
}

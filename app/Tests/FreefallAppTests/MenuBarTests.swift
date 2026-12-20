import AppKit
import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class SilentMenuBarMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    func start() throws {}
    func stop() {}
}

@MainActor
private func makeMenuBarDelegate() -> (AppDelegate, AppState, NSStatusItem, () -> Void) {
    _ = NSApplication.shared
    let suite = "ai.freefall.app.menubar-tests.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let state = AppState(store: store, mic: SilentMenuBarMic())
    state.keyIsSaved = { _ in false }
    state.provider = "Anthropic"
    state.model = BrainLaunch.provider(named: "Anthropic").defaultModel
    state.captureMode = .screen
    state.status = .off
    state.label = .idle
    state.listening = false
    state.live = false

    let delegate = AppDelegate(state: state)
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    delegate.configureStatusItem(item)
    delegate.statusItem = item
    let cleanup = {
        delegate.commandPanel?.close()
        delegate.commandPanel = nil
        NSStatusBar.system.removeStatusItem(item)
        store.removePersistentDomain(forName: suite)
    }
    return (delegate, state, item, cleanup)
}

@MainActor
@Test func statusItemStaysIconOnlyWhenConnectedOrDisconnected() throws {
    let (delegate, state, item, cleanup) = makeMenuBarDelegate()
    defer { cleanup() }
    let button = try #require(item.button)

    // Disconnected: compact square icon only, tooltip & accessibility intact.
    state.status = .off
    delegate.refreshIndicator()
    #expect(item.length == NSStatusItem.squareLength)
    #expect(button.title == "")
    #expect(button.imagePosition == .imageOnly)
    #expect(button.image?.isTemplate == true)
    #expect(button.toolTip == "Freefall: hold \(state.companion.talk.display) to talk. Not sending anything.")
    #expect(button.accessibilityLabel() == "Freefall")

    // Connected and idle (would previously show "Shared with Anthropic when you ask"):
    // still icon-only, full status text stays in tooltip and accessibility label.
    state.status = .connected
    state.label = .idle
    delegate.refreshIndicator()
    #expect(item.length == NSStatusItem.squareLength)
    #expect(button.title == "")
    #expect(button.imagePosition == .imageOnly)
    #expect(button.image?.isTemplate == true)
    #expect(button.toolTip == "\(state.sendingText). Hold \(state.companion.talk.display) to talk.")
    #expect(button.accessibilityLabel() == "Freefall. \(state.sendingText)")

    // Connected and active (working): stays icon-only, orange dot (non-template),
    // accessibility label includes the activity word and sharing text.
    state.label = .working
    delegate.refreshIndicator()
    #expect(item.length == NSStatusItem.squareLength)
    #expect(button.title == "")
    #expect(button.imagePosition == .imageOnly)
    #expect(button.image?.isTemplate == false)
    #expect(button.toolTip == "\(state.sendingText). Hold \(state.companion.talk.display) to talk.")
    #expect(button.accessibilityLabel() == "Freefall, Working. \(state.sendingText)")
}

@MainActor
@Test func statusItemConfiguresIconOnlyActionTarget() throws {
    let (delegate, _, item, cleanup) = makeMenuBarDelegate()
    defer { cleanup() }
    let button = try #require(item.button)

    #expect(button.target === delegate)
    #expect(button.action == #selector(AppDelegate.togglePopover))
    #expect(button.title == "")
    #expect(button.imagePosition == .imageOnly)
    #expect(item.length == NSStatusItem.squareLength)
}

@Test func toggleActionCoversHiddenVisibleBuriedPopoverAndTransientBounce() {
    // Hidden -> open.
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: false, panelIsKey: false, panelOnActiveSpace: false
    ) == .open)

    // Popover shown and visible on active Space -> close.
    #expect(CommandBox.toggleAction(
        popoverShown: true, popoverOnActiveSpace: true, popoverVisibleOnScreen: true,
        panelVisible: false, panelIsKey: false, panelOnActiveSpace: false
    ) == .closePopover)

    // Popover stranded on another Space or occluded -> reopen on current Space.
    #expect(CommandBox.toggleAction(
        popoverShown: true, popoverOnActiveSpace: false, popoverVisibleOnScreen: true,
        panelVisible: false, panelIsKey: false, panelOnActiveSpace: false
    ) == .open)
    #expect(CommandBox.toggleAction(
        popoverShown: true, popoverOnActiveSpace: true, popoverVisibleOnScreen: false,
        panelVisible: false, panelIsKey: false, panelOnActiveSpace: false
    ) == .open)

    // Floating panel visible + key + on active Space + unoccluded -> close.
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: true, panelIsKey: true,
        panelOnActiveSpace: true, panelVisibleOnScreen: true
    ) == .closePanel)

    // Floating panel visible but behind another app (not key) -> open / bring to front.
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: true, panelIsKey: false,
        panelOnActiveSpace: true, panelVisibleOnScreen: true
    ) == .open)

    // Floating panel visible on another Space -> open / move to active Space.
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: true, panelIsKey: true,
        panelOnActiveSpace: false, panelVisibleOnScreen: true
    ) == .open)

    // Floating panel visible but occluded -> open / bring to front.
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: true, panelIsKey: true,
        panelOnActiveSpace: true, panelVisibleOnScreen: false
    ) == .open)

    // Transient close bounce: ignore within bounceWindow, open once expired.
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: false, panelIsKey: false, panelOnActiveSpace: false,
        transientCloseAge: 0.01
    ) == .ignore)
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: false, panelIsKey: false, panelOnActiveSpace: false,
        transientCloseAge: CommandBox.transientCloseBounceWindow - 0.01
    ) == .ignore)
    #expect(CommandBox.toggleAction(
        popoverShown: false, panelVisible: false, panelIsKey: false, panelOnActiveSpace: false,
        transientCloseAge: CommandBox.transientCloseBounceWindow
    ) == .open)
}

@MainActor
@Test func transientPopoverCloseSuppressesBounceAndConsumesGuardOnNextClick() {
    let (delegate, _, _, cleanup) = makeMenuBarDelegate()
    defer { cleanup() }

    var now: TimeInterval = 100.0
    delegate.clock = { now }

    // Initially closed: click should open.
    #expect(delegate.currentToggleAction() == .open)

    // AppKit dismisses a `.transient` popover on mouseDown -> popoverWillClose fires.
    delegate.popoverWillClose(Notification(name: NSPopover.willCloseNotification, object: delegate.popover))
    #expect(delegate.lastTransientPopoverClose == 100.0)

    // Same-click action arriving 20ms later must be ignored instead of reopening.
    now = 100.02
    #expect(delegate.currentToggleAction() == .ignore)

    // Running togglePopover consumes the bounce guard so an immediate second click opens.
    delegate.togglePopover()
    #expect(delegate.lastTransientPopoverClose == nil)
    #expect(delegate.currentToggleAction() == .open)

    // If no click consumed it, the bounce guard expires after the window.
    delegate.popoverWillClose(Notification(name: NSPopover.willCloseNotification, object: delegate.popover))
    now += CommandBox.transientCloseBounceWindow + 0.01
    #expect(delegate.currentToggleAction() == .open)

    // Programmatic close clears any transient timestamp so a follow-up click always opens.
    delegate.lastTransientPopoverClose = now
    delegate.closePopoverProgrammatically()
    #expect(delegate.lastTransientPopoverClose == nil)
    #expect(delegate.currentToggleAction() == .open)
}

@MainActor
@Test func floatingPanelUsesActiveSpaceAndFullScreenCollectionBehavior() throws {
    let (delegate, _, _, cleanup) = makeMenuBarDelegate()
    defer { cleanup() }

    guard let screen = NSScreen.main ?? NSScreen.screens.first else { return }
    delegate.showCommandPanel(on: screen)
    let panel = try #require(delegate.commandPanel)
    #expect(panel.collectionBehavior.contains(.moveToActiveSpace))
    #expect(panel.collectionBehavior.contains(.fullScreenAuxiliary))
    #expect(panel.level == .floating)
    #expect(!panel.hidesOnDeactivate)
}

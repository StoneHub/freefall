import Testing
import FreefallCore
@testable import FreefallClient

struct FrameGateDriftTests {
    @Test func reportsGradualChangesAgainstTheLastChangedFrame() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        let changedCell = 10 * FrameGate.cols + 9
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])

        grid[changedCell] = 84
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        grid[changedCell] = 88
        #expect(gate.feed(grid, width: 1280, height: 800) == [45, 50, 5, 5])
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
    }

    @Test func oppositeCornerChangesDoNotMarkStaticCenterStale() throws {
        var gate = FrameGate(threshold: 6)
        let base = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        let firstChange = gate.feedChange(base, width: 1280, height: 800)
        let first = try #require(firstChange)

        var updated = base
        updated[0] = 200  // top-left corner
        updated[(FrameGate.rows - 1) * FrameGate.cols + (FrameGate.cols - 1)] = 200  // bottom-right corner
        let secondChange = gate.feedChange(updated, width: 1280, height: 800)
        let second = try #require(secondChange)
        // Bounding rect still covers the whole screen for wire compatibility.
        #expect(second.rect == [0, 0, 1280, 800])

        var history = FrameHistory(staleMs: 1500)
        history.record(seq: 1, ts: 0.0, changedRect: first.rect, changedCells: first.cells)
        history.record(seq: 2, ts: 1.0, changedRect: second.rect, changedCells: second.cells)

        // Static button in the middle stays fresh after staleMs.
        #expect(!history.isStale(seq: 1, now: 2.5, point: (640, 400), radius: 48))
        // Real changes near either corner still mark those clicks stale.
        #expect(history.isStale(seq: 1, now: 2.5, point: (10, 10), radius: 48))
        #expect(history.isStale(seq: 1, now: 2.5, point: (1270, 790), radius: 48))
    }
}

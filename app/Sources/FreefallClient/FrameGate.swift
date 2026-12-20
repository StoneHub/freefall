import CoreGraphics
import Foundation
import FreefallCore

/// Cheap change detection for screen frames: a dense 256 x 160 luma sample
/// grid per frame (one point every ~5 px of a 1280 px frame); a frame counts
/// as changed when any point moves by more than `threshold`. Returns the
/// changed region in frame pixels, plus a localized 64 x 40 cell mask for
/// stale-target checks. Pure, unit tested.
///
/// The grid used to be 32 x 20 with four points per cell, which missed small
/// changes such as a few typed characters or a label update. ScreenCaptureKit
/// then stops delivering frames for the idle screen, so the brain planned and
/// verified on a frame from before the action until something else moved.
public struct FrameGate {
    public static let cols = 256, rows = 160
    /// Coarse grid for localized stale-target checks (exact 4 x 4 blocks of the luma grid).
    public static let changeCols = 64, changeRows = 40
    public var threshold: Int
    public private(set) var last: [UInt8]?

    public struct Change: Equatable, Sendable {
        public var rect: [Int]
        public var cells: FrameChangeGrid
    }

    public init(threshold: Int = 6) { self.threshold = threshold }

    /// Sample a luma grid from 32-bit BGRA (or RGBA) pixels.
    public static func grid(bytes: UnsafeRawPointer, width: Int, height: Int, bytesPerRow: Int) -> [UInt8] {
        var out = [UInt8](repeating: 0, count: cols * rows)
        let p = bytes.assumingMemoryBound(to: UInt8.self)
        // Sample at cell centers so a cell's point is not always its first pixel.
        let xs = (0..<cols).map { min(width - 1, ($0 * width + width / 2) / cols) * 4 }
        for r in 0..<rows {
            let row = p + min(height - 1, (r * height + height / 2) / rows) * bytesPerRow
            for c in 0..<cols {
                let o = xs[c]
                out[r * cols + c] = UInt8((Int(row[o]) * 29 + Int(row[o + 1]) * 150 + Int(row[o + 2]) * 77) >> 8)
            }
        }
        return out
    }

    /// Feed a grid; returns nil when unchanged, else the changed rect
    /// `[x, y, w, h]` in a `width` x `height` frame and its coarse cell mask.
    public mutating func feedChange(_ grid: [UInt8], width: Int, height: Int) -> Change? {
        guard let prev = last, prev.count == grid.count else {
            last = grid
            return Change(rect: [0, 0, width, height],
                          cells: .full(cols: Self.changeCols, rows: Self.changeRows, width: width, height: height))
        }
        var minC = Int.max, minR = Int.max, maxC = -1, maxR = -1
        var rowMasks = [UInt64](repeating: 0, count: Self.changeRows)
        let colStep = Self.cols / Self.changeCols
        let rowStep = Self.rows / Self.changeRows
        for i in 0..<grid.count where abs(Int(grid[i]) - Int(prev[i])) > threshold {
            let r = i / Self.cols, c = i % Self.cols
            minC = min(minC, c); maxC = max(maxC, c); minR = min(minR, r); maxR = max(maxR, r)
            rowMasks[r / rowStep] |= UInt64(1) << (c / colStep)
        }
        guard maxC >= 0 else { return nil }
        // Keep the baseline until a change is reported so successive small
        // updates can accumulate instead of disappearing into heartbeats.
        last = grid
        let cw = Double(width) / Double(Self.cols), rh = Double(height) / Double(Self.rows)
        let x = Int(Double(minC) * cw), y = Int(Double(minR) * rh)
        let rect = [x, y, Int(Double(maxC + 1) * cw) - x, Int(Double(maxR + 1) * rh) - y]
        let cells = FrameChangeGrid(cols: Self.changeCols, rows: Self.changeRows, width: width, height: height, rowMasks: rowMasks)
        return Change(rect: rect, cells: cells)
    }

    /// Feed a grid; returns nil when unchanged, else the changed rect
    /// `[x, y, w, h]` in a `width` x `height` frame.
    public mutating func feed(_ grid: [UInt8], width: Int, height: Int) -> [Int]? {
        feedChange(grid, width: width, height: height)?.rect
    }

    public mutating func reset() { last = nil }
}

import Foundation

/// Runs `apply` once at a time and always once more after the last `request`,
/// so the newest state wins. The capture filter follows Freefall's own panels
/// this way: a display change rebuilds two sets of them, and of two updates
/// under way at once the older could finish last and stay.
@MainActor final class LatestRefresh {
    /// Reads the state as it is now and applies it. False: not all of it could
    /// be applied yet (a new panel the system does not list), so try again.
    private let apply: @Sendable () async -> Bool
    private let pause: Double
    private let retries: Int
    private let slowly: Double
    private var requests = 0
    private(set) var running = false

    /// Tried again every `pause` seconds, `retries` times, then every `slowly`
    /// seconds until it is complete.
    nonisolated init(pause: Double = 0.2, retries: Int = 5, slowly: Double = 5, apply: @escaping @Sendable () async -> Bool) {
        self.apply = apply
        self.pause = pause
        self.retries = retries
        self.slowly = slowly
    }

    func request() {
        requests += 1
        guard !running else { return }
        running = true
        Task { await run() }
    }

    private func run() async {
        var left = retries
        while true {
            let seen = requests
            let complete = await apply()
            if requests != seen { left = retries; continue }
            if complete { break }
            left -= 1
            // A new request cuts the slow wait short.
            var waited = 0.0
            repeat {
                try? await Task.sleep(nanoseconds: UInt64(pause * 1e9))
                waited += pause
            } while left < 0 && waited < slowly && requests == seen
        }
        running = false
    }
}

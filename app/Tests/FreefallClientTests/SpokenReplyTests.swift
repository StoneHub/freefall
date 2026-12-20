import AVFoundation
import Foundation
import Testing
@testable import FreefallClient

/// Spoken replies: the on-device voice renders real audio for a `say` line.
/// Rendered to buffers with AVSpeechSynthesizer.write, never played.
/// FREEFALL_REPLY_WAV=<path> also writes the audio to a WAV there, so a
/// speech-to-text check can compare it with the reply text (README: Voice that stays on your Mac).
@Suite struct SpokenReplyTests {
    static let reply = "I typed hello"

    enum RenderError: Error, Equatable {
        case cancelled
        case timedOut
    }

    enum FinishEvent {
        case finished
        case cancelled
    }

    private final class FinishDelegate: NSObject, AVSpeechSynthesizerDelegate, @unchecked Sendable {
        private let onEvent: (FinishEvent) -> Void
        init(_ onEvent: @escaping (FinishEvent) -> Void) { self.onEvent = onEvent }
        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
            onEvent(.finished)
        }
        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
            onEvent(.cancelled)
        }
    }

    private final class Collector: @unchecked Sendable {
        let lock = NSLock()
        let path: String?
        var frames = 0
        var rate = 0.0
        var peak: Float = 0
        var file: AVAudioFile?
        var finished = false
        var continuation: CheckedContinuation<(frames: Int, rate: Double, peak: Float), any Error>?
        var timer: Task<Void, Never>?
        var stop: (() -> Void)?

        init(path: String?) { self.path = path }

        func handleBuffer(_ buffer: AVAudioBuffer) {
            lock.lock()
            let already = finished
            if !already, let pcm = buffer as? AVAudioPCMBuffer, pcm.frameLength > 0 {
                frames += Int(pcm.frameLength)
                rate = pcm.format.sampleRate
                if let ch = pcm.floatChannelData?[0] {
                    for i in 0..<Int(pcm.frameLength) { peak = max(peak, abs(ch[i])) }
                } else if let ch = pcm.int16ChannelData?[0] {
                    for i in 0..<Int(pcm.frameLength) { peak = max(peak, abs(Float(ch[i]) / 32768)) }
                }
                if let path {
                    if file == nil {
                        file = try? AVAudioFile(
                            forWriting: URL(fileURLWithPath: path),
                            settings: pcm.format.settings,
                            commonFormat: pcm.format.commonFormat,
                            interleaved: pcm.format.isInterleaved
                        )
                    }
                    try? file?.write(from: pcm)
                }
                lock.unlock()
                return
            }
            lock.unlock()
            if !already { complete(.success(())) }  // an empty buffer marks the end on older macOS
        }

        func handleEvent(_ event: FinishEvent) {
            switch event {
            case .finished: complete(.success(()))
            case .cancelled: complete(.failure(RenderError.cancelled))
            }
        }

        func setStop(_ fn: @escaping () -> Void) {
            lock.lock()
            stop = fn
            let stopNow = finished
            lock.unlock()
            if stopNow { fn() }
        }

        func complete(_ outcome: Result<Void, any Error>) {
            lock.lock()
            guard !finished else {
                lock.unlock()
                return
            }
            finished = true
            // Close AVAudioFile before resuming so the WAV header is flushed even
            // if the synthesizer retains the write callback past didFinish.
            file = nil
            let result: Result<(frames: Int, rate: Double, peak: Float), any Error> = outcome.map { (frames, rate, peak) }
            let cont = continuation
            continuation = nil
            let t = timer
            timer = nil
            let stopFn = outcomeFailure(outcome) ? stop : nil
            lock.unlock()
            t?.cancel()
            stopFn?()
            cont?.resume(with: result)
        }

        private func outcomeFailure(_ outcome: Result<Void, any Error>) -> Bool {
            if case .failure = outcome { return true }
            return false
        }
    }

    static func collect(
        to path: String?,
        timeout: Duration = .seconds(10),
        start: (@escaping (AVAudioBuffer) -> Void, @escaping (FinishEvent) -> Void) -> (() -> Void)
    ) async throws -> (frames: Int, rate: Double, peak: Float) {
        let collector = Collector(path: path)
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { done in
                collector.lock.lock()
                collector.continuation = done
                collector.lock.unlock()
                if Task.isCancelled {
                    collector.complete(.failure(CancellationError()))
                    return
                }
                let timer = Task {
                    do {
                        try await Task.sleep(for: timeout)
                        collector.complete(.failure(RenderError.timedOut))
                    } catch {}
                }
                collector.lock.lock()
                let already = collector.finished
                if !already { collector.timer = timer }
                collector.lock.unlock()
                if already {
                    timer.cancel()
                    return
                }
                let stop = start(
                    { collector.handleBuffer($0) },
                    { collector.handleEvent($0) }
                )
                collector.setStop(stop)
            }
        } onCancel: {
            collector.complete(.failure(CancellationError()))
        }
    }

    /// Renders `u` and returns (frames, sample rate, peak 0...1).
    static func render(
        _ u: AVSpeechUtterance,
        to path: String?,
        timeout: Duration = .seconds(10)
    ) async throws -> (frames: Int, rate: Double, peak: Float) {
        let synth = AVSpeechSynthesizer()
        var delegate: FinishDelegate?
        let result = try await collect(to: path, timeout: timeout) { onBuffer, onEvent in
            // macOS 27.3 fires didFinish without emitting a trailing 0-frame PCM buffer.
            let d = FinishDelegate(onEvent)
            delegate = d
            synth.delegate = d
            synth.write(u, toBufferCallback: onBuffer)
            return { synth.stopSpeaking(at: .immediate) }
        }
        withExtendedLifetime((synth, delegate)) {}
        return result
    }

    @Test func onDeviceVoiceRendersTheReply() async throws {
        let speech = SystemSpeech()
        #expect(speech.utterance("   ") == nil)  // a blank line is never spoken
        let u = try #require(speech.utterance("  \(Self.reply)\n"))
        #expect(u.speechString == Self.reply)
        let out = ProcessInfo.processInfo.environment["FREEFALL_REPLY_WAV"]
        let r = try await Self.render(u, to: out)
        #expect(r.rate > 0)
        let seconds = Double(r.frames) / r.rate
        // Three words at normal speed: well under a second is silence or a
        // stub, several seconds a stuck voice.
        #expect(seconds > 0.4 && seconds < 5, "rendered \(seconds) s")
        #expect(r.peak > 0.05, "peak \(r.peak): the audio is not silent")
    }

    private static func pcmBuffer(frames: AVAudioFrameCount, rate: Double = 24_000, sample: Float = 0.25) -> AVAudioPCMBuffer {
        let format = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)!
        buffer.frameLength = frames
        if let ch = buffer.floatChannelData?[0] {
            for i in 0..<Int(frames) { ch[i] = sample }
        }
        return buffer
    }

    @Test func collectFlushesWavBeforeReturnWhenCallbackOutlivesDidFinish() async throws {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("freefall-reply-flush-\(UUID().uuidString).wav")
        defer { try? FileManager.default.removeItem(at: url) }
        var retainedCallback: ((AVAudioBuffer) -> Void)?
        let r = try await Self.collect(to: url.path) { onBuffer, onEvent in
            retainedCallback = onBuffer
            onBuffer(Self.pcmBuffer(frames: 12_000))
            onEvent(.finished)
            return {}
        }
        #expect(r.frames == 12_000)
        #expect(r.rate == 24_000)
        #expect(abs(r.peak - 0.25) < 0.0001)
        // Reopen immediately while `retainedCallback` is still alive.
        let file = try AVAudioFile(forReading: url)
        #expect(file.length == 12_000)
        withExtendedLifetime(retainedCallback) {}
    }

    @Test func collectIgnoresLateCancelAfterEmptyBuffer() async throws {
        let r = try await Self.collect(to: nil) { onBuffer, onEvent in
            onBuffer(Self.pcmBuffer(frames: 6_000))
            onBuffer(Self.pcmBuffer(frames: 0))
            onEvent(.cancelled)
            return {}
        }
        #expect(r.frames == 6_000)
    }

    @Test func collectThrowsOnCancelWithPartialAudio() async {
        await #expect(throws: RenderError.cancelled) {
            try await Self.collect(to: nil) { onBuffer, onEvent in
                onBuffer(Self.pcmBuffer(frames: 12_000))
                onEvent(.cancelled)
                return {}
            }
        }
    }

    @Test func collectThrowsOnTimeoutAndStopsSynthesizer() async {
        final class Flag: @unchecked Sendable {
            let lock = NSLock()
            var stopped = false
        }
        let flag = Flag()
        await #expect(throws: RenderError.timedOut) {
            try await Self.collect(to: nil, timeout: .milliseconds(50)) { _, _ in
                return { flag.lock.withLock { flag.stopped = true } }
            }
        }
        #expect(flag.lock.withLock { flag.stopped })
    }

    @Test func collectThrowsOnTaskCancellationAndStopsSynthesizer() async {
        final class Flag: @unchecked Sendable {
            let lock = NSLock()
            var stopped = false
        }
        let flag = Flag()
        let task = Task {
            try await Self.collect(to: nil, timeout: .seconds(5)) { _, _ in
                return { flag.lock.withLock { flag.stopped = true } }
            }
        }
        try? await Task.sleep(for: .milliseconds(20))
        task.cancel()
        await #expect(throws: CancellationError.self) {
            try await task.value
        }
        #expect(flag.lock.withLock { flag.stopped })
    }
}

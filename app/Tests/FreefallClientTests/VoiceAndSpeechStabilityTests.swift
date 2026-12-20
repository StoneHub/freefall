import AVFoundation
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct VoiceAndSpeechStabilityTests {
    // MARK: - VoicePlayer & MicStreamer route changes

    @Test func voicePlayerFlushOnHaltedEngineAndConfigChangeNeverCrashes() {
        let player = VoicePlayer()
        // Flush before starting is a safe no-op.
        player.flush()
        #expect(!player.started)

        // Simulate engine previously started while CoreAudio halted it.
        player.started = true
        player.flush()
        #expect(!player.started)

        // Configuration change notification resets started.
        player.started = true
        NotificationCenter.default.post(name: .AVAudioEngineConfigurationChange, object: player.engine)
        #expect(!player.started)
        player.flush()
        #expect(!player.started)
        player.stop()
    }

    @Test func micStreamerHandlesConfigChangeCleanly() {
        let mic = MicStreamer()
        let fmt = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 480)!
        buf.frameLength = 480
        mic.handle(buf)
        #expect(mic.converter != nil)

        NotificationCenter.default.post(name: .AVAudioEngineConfigurationChange, object: mic.engine)
        #expect(!mic.running)
        #expect(mic.converter == nil)
        mic.stop()
    }

    // MARK: - AppleOnDeviceSpeech timeout

    @Test func onDeviceRecognitionTimeoutCancelsTaskAndResumesOnce() async {
        final class State: @unchecked Sendable {
            private let lock = NSLock()
            var cancelled = 0
            var lateCallback: ((Result<String, Error>) -> Void)?
            func cancel() { lock.withLock { cancelled += 1 } }
            func getCancelled() -> Int { lock.withLock { cancelled } }
            func setCallback(_ cb: @escaping (Result<String, Error>) -> Void) { lock.withLock { lateCallback = cb } }
            func fireLate() { lock.withLock { lateCallback }?(.success("late result")) }
        }
        let state = State()
        do {
            _ = try await AppleOnDeviceSpeech.awaitRecognition(timeout: 0.05) { finish in
                state.setCallback(finish)
                return { state.cancel() }
            }
            Issue.record("Expected timeout error")
        } catch let err as OnDeviceSpeechError {
            #expect(err == .timedOut)
        } catch {
            Issue.record("Unexpected error: \(error)")
        }
        #expect(state.getCancelled() == 1)
        // Late callback after timeout must not crash (continuation resumed once).
        state.fireLate()
        #expect(AppleOnDeviceSpeech().timeout == 8.0)
    }

    @Test func onDeviceRecognitionReturnsResultBeforeTimeoutWithoutCancelling() async throws {
        final class Flag: @unchecked Sendable {
            private let lock = NSLock()
            var cancelled = false
            func set() { lock.withLock { cancelled = true } }
            func get() -> Bool { lock.withLock { cancelled } }
        }
        let flag = Flag()
        let text = try await AppleOnDeviceSpeech.awaitRecognition(timeout: 1.0) { finish in
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.02) {
                finish(.success("open notes"))
            }
            return { flag.set() }
        }
        #expect(text == "open notes")
        #expect(!flag.get())
    }

    // MARK: - BrainConnection invalidation

    @Test func brainConnectionCloseInvalidatesSessionWithoutLeakingOnUnused() {
        let unused = BrainConnection(url: URL(string: "ws://127.0.0.1:9/v1/session")!)
        unused.close()
        #expect(!unused.isInvalidated)

        let conn = BrainConnection(url: URL(string: "ws://127.0.0.1:9/v1/session")!)
        _ = conn.session  // force creation without opening a live socket
        conn.close()
        #expect(conn.isInvalidated)
        #expect(!conn.isOpen)
        // Second close is a safe no-op.
        conn.close()
        #expect(conn.isInvalidated)
    }

    // MARK: - Executor Drive open frontmost verification

    @Test func driveOpenVerifiesFrontmostWithAXFallbackAndRefusesStuckApp() {
        // Case 1: app never comes frontmost even after AX activation -> open_not_frontmost.
        var axCalls = 0
        let stuck = Executor(mode: .drive, poster: RecordingPoster())
        stuck.openFrontmostWait = 0.02
        stuck.resolveOpen = { _ in .app(path: "/Applications/FakeApp.app") }
        stuck.performOpen = { _, _ in nil }
        stuck.runningPID = { _ in 4242 }
        stuck.frontmostPID = { 1111 }
        stuck.activateAppAX = { pid in axCalls += 1; return pid == 4242 }
        let failed = stuck.open("FakeApp")
        #expect(!failed.ok)
        #expect(failed.via == "workspace")
        #expect(failed.error == "open_not_frontmost: FakeApp did not come to front")
        #expect(axCalls == 1)

        // Case 2: app comes forward after AX fallback -> ok.
        var front: pid_t = 1111
        let recovered = Executor(mode: .drive, poster: RecordingPoster())
        recovered.openFrontmostWait = 0.02
        recovered.resolveOpen = { _ in .app(path: "/Applications/FakeApp.app") }
        recovered.performOpen = { _, _ in nil }
        recovered.runningPID = { _ in 4242 }
        recovered.frontmostPID = { front }
        recovered.activateAppAX = { pid in front = pid; return true }
        let ok = recovered.open("FakeApp")
        #expect(ok.ok && ok.via == "workspace")

        // Case 3: background mode never requires frontmost.
        var bgAxCalls = 0
        let bg = Executor(mode: .background, poster: RecordingPoster())
        bg.openFrontmostWait = 0.02
        bg.resolveOpen = { _ in .app(path: "/Applications/FakeApp.app") }
        bg.performOpen = { _, _ in nil }
        bg.runningPID = { _ in 4242 }
        bg.frontmostPID = { 1111 }
        bg.activateAppAX = { _ in bgAxCalls += 1; return true }
        let bgOut = bg.open("FakeApp")
        #expect(bgOut.ok && bgAxCalls == 0)
    }
}

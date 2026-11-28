@preconcurrency import AVFoundation
import XCTest
@testable import RecordingCore

/// Capture source driven by the test instead of a device.
final class FakeSource: CaptureSource, @unchecked Sendable {
    let track: RecordingTrackID
    let deviceName: String? = "Fake device"
    var failure: CaptureError?
    private(set) var starts = 0
    private var deliver: (@Sendable (AVAudioPCMBuffer, Double) -> Void)?

    init(_ track: RecordingTrackID, failure: CaptureError? = nil) {
        self.track = track
        self.failure = failure
    }

    func start(deliver: @escaping @Sendable (AVAudioPCMBuffer, Double) -> Void) throws {
        if let failure { throw failure }
        starts += 1
        self.deliver = deliver
    }

    func stop() { deliver = nil }

    /// Delivers `seconds` of host time from a device whose real rate is `actualRate` while it
    /// reports `nominalRate`. A 1 kHz burst plays during host seconds `burst` after `origin`.
    func play(origin: Double, from start: Double, seconds: Double, nominalRate: Double, actualRate: Double,
              burst: ClosedRange<Double>? = nil) {
        let frames = 1_024
        var produced = 0
        let total = Int(seconds * actualRate)
        let firstSample = Int(start * actualRate)
        while produced < total, let deliver {
            let buffer = AVAudioPCMBuffer(pcmFormat: monoFormat(sampleRate: nominalRate), frameCapacity: AVAudioFrameCount(frames))!
            buffer.frameLength = AVAudioFrameCount(frames)
            let data = buffer.floatChannelData![0]
            for i in 0..<frames {
                let t = Double(firstSample + produced + i) / actualRate
                data[i] = burst.map { $0.contains(t) ? Float(0.5 * sin(2 * .pi * 1_000 * t)) : 0 } ?? 0
            }
            deliver(buffer, origin + Double(firstSample + produced) / actualRate)
            produced += frames
        }
    }
}

final class HostClock: @unchecked Sendable {
    var seconds = 1_000.0
    var date = Date(timeIntervalSince1970: 1_800_000_000)
}

final class SessionTests: XCTestCase {
    var root: URL!
    let scope = RecordingScope(serverOrigin: "https://cognis.example", account: "Filip@Example.com")

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent("recording-tests-" + UUID().uuidString)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
    }

    private func session(_ sources: [FakeSource], host: HostClock, chunkSeconds: Double = 10) -> (RecordingSession, RecordingStore) {
        let store = RecordingStore(root: root)
        let manifest = RecordingManifest(scope: scope, startedAt: Date(timeIntervalSince1970: 1_800_000_000))
        return (RecordingSession(store: store, manifest: manifest, sources: sources, chunkSeconds: chunkSeconds,
                                 hostNow: { host.seconds }), store)
    }

    /// First sample position (seconds) above the threshold in one channel of the export.
    private func onset(_ url: URL, channel: Int) throws -> Double? {
        let file = try AVAudioFile(forReading: url)
        let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length))!
        try file.read(into: buffer)
        let data = buffer.floatChannelData![channel]
        for i in 0..<Int(buffer.frameLength) where abs(data[i]) > 0.2 {
            return Double(i) / file.processingFormat.sampleRate
        }
        return nil
    }

    func testDriftingTracksStayAlignedInTheStereoExport() throws {
        let mic = FakeSource(.microphone)
        let system = FakeSource(.system)
        let host = HostClock()
        let (session, store) = session([mic, system], host: host)
        XCTAssertEqual(try session.start(), [])
        // The system device runs 1000 ppm fast: counted samples alone would put its burst 50 ms late.
        mic.play(origin: 1_000, from: 0, seconds: 60, nominalRate: 48_000, actualRate: 48_000, burst: 50...50.5)
        system.play(origin: 1_000, from: 0, seconds: 60, nominalRate: 44_100, actualRate: 44_100 * 1.001, burst: 50...50.5)
        host.seconds = 1_060
        let stopped = try session.stop()
        XCTAssertEqual(stopped.state, .review)
        XCTAssertEqual(Set(stopped.chunks.map(\.track)), [.microphone, .system])

        let export = try RecordingExporter.export(stopped, store: store)
        let url = store.file(stopped, export.file)
        let file = try AVAudioFile(forReading: url)
        XCTAssertEqual(file.fileFormat.channelCount, 2)
        XCTAssertEqual(file.fileFormat.sampleRate, 48_000)
        XCTAssertEqual(Double(export.durationMs), 60_000, accuracy: 100)
        XCTAssertEqual(export.sha256, try RecordingExporter.sha256(url))
        let micOnset = try XCTUnwrap(try onset(url, channel: 0))
        let systemOnset = try XCTUnwrap(try onset(url, channel: 1))
        XCTAssertEqual(micOnset, 50, accuracy: 0.025)
        XCTAssertEqual(systemOnset, 50, accuracy: 0.025)
        XCTAssertEqual(systemOnset, micOnset, accuracy: 0.025)
    }

    func testPauseCutsTheAudioAndRecordsAGap() throws {
        let mic = FakeSource(.microphone)
        let host = HostClock()
        let store = RecordingStore(root: root)
        let session = RecordingSession(
            store: store, manifest: RecordingManifest(scope: scope, startedAt: host.date), sources: [mic],
            hostNow: { host.seconds }, now: { host.date })
        try session.start()
        mic.play(origin: 1_000, from: 0, seconds: 5, nominalRate: 48_000, actualRate: 48_000, burst: 4...5)
        host.seconds = 1_005
        try session.pause()
        XCTAssertEqual(session.manifest.state, .paused)
        mic.play(origin: 1_000, from: 5, seconds: 30, nominalRate: 48_000, actualRate: 48_000) // stopped: nothing arrives
        host.seconds = 1_035
        host.date.addTimeInterval(30)
        try session.resume()
        XCTAssertEqual(mic.starts, 2)
        mic.play(origin: 1_000, from: 35, seconds: 5, nominalRate: 48_000, actualRate: 48_000, burst: 35...36)
        host.seconds = 1_040
        let stopped = try session.stop()
        XCTAssertEqual(stopped.gaps, [RecordingGapEntry(atMs: 5_000, durationMs: 30_000, reason: .paused)])
        let export = try RecordingExporter.export(stopped, store: store)
        XCTAssertEqual(Double(export.durationMs), 10_000, accuracy: 100)
        // The burst after resume starts right where the pause cut the recording.
        let url = store.file(stopped, export.file)
        let file = try AVAudioFile(forReading: url)
        let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length))!
        try file.read(into: buffer)
        let data = buffer.floatChannelData![0]
        let loudAround = { (second: Double) -> Bool in
            let index = Int(second * 48_000)
            return (index..<(index + 480)).contains { abs(data[$0]) > 0.2 }
        }
        XCTAssertTrue(loudAround(4.5))
        XCTAssertTrue(loudAround(5.5))
        XCTAssertFalse(loudAround(7.0))
        XCTAssertTrue(file.processingFormat.channelCount == 2)
    }

    func testCrashRecoveryKeepsFinalizedChunksAndMarksTheRecordingInterrupted() throws {
        let mic = FakeSource(.microphone)
        let host = HostClock()
        let (session, store) = session([mic], host: host)
        try session.start()
        mic.play(origin: 1_000, from: 0, seconds: 25, nominalRate: 48_000, actualRate: 48_000, burst: 0...25)
        XCTAssertEqual(session.manifest.chunks.count, 2) // the third chunk is still open
        let chunks = store.chunksDirectory(session.manifest)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: chunks.path).count, 3)

        // The app dies here; the next launch recovers from disk alone.
        let recovered = try RecordingStore(root: root).recover()
        XCTAssertEqual(recovered.map(\.state), [.interrupted])
        XCTAssertEqual(Double(recovered[0].durationMs), 20_000, accuracy: 50) // chunks end on buffer boundaries
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: chunks.path).sorted(),
                       recovered[0].chunks.map(\.file).sorted())
        let export = try RecordingExporter.export(recovered[0], store: store)
        XCTAssertEqual(Double(export.durationMs), 20_000, accuracy: 100)
    }

    func testDeniedTrackIsReportedAndTheOtherTrackRecords() throws {
        let mic = FakeSource(.microphone)
        let system = FakeSource(.system, failure: .permissionDenied(.system))
        let host = HostClock()
        let (session, store) = session([mic, system], host: host)
        XCTAssertEqual(try session.start(), [.permissionDenied(.system)])
        XCTAssertEqual(session.manifest.tracks.map(\.available), [true, false])
        mic.play(origin: 1_000, from: 0, seconds: 3, nominalRate: 48_000, actualRate: 48_000, burst: 1...2)
        host.seconds = 1_003
        let export = try RecordingExporter.export(try session.stop(), store: store)
        let url = store.file(session.manifest, export.file)
        XCTAssertEqual(try XCTUnwrap(try onset(url, channel: 0)), 1, accuracy: 0.025)
        XCTAssertNil(try onset(url, channel: 1))
    }

    func testStartFailsWhenNoTrackCanRecord() throws {
        let (session, _) = session([FakeSource(.microphone, failure: .permissionDenied(.microphone))], host: HostClock())
        XCTAssertThrowsError(try session.start()) { XCTAssertEqual($0 as? CaptureError, .noTrack) }
    }
}

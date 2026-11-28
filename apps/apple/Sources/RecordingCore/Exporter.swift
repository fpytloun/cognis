@preconcurrency import AVFoundation
import CryptoKit
import Foundation

/// Builds the single uploaded file: one stereo AAC M4A at 48 kHz, channel 0 microphone and
/// channel 1 system audio. A missing track is silent. Chunks are placed by their timeline
/// position, so device rate changes and late-starting tracks stay aligned.
public enum RecordingExporter {
    public static let sampleRate = 48_000.0
    public static let fileName = "recording.m4a"
    private static let block: AVAudioFrameCount = 4_096

    public static func export(_ manifest: RecordingManifest, store: RecordingStore) throws -> ExportedAudio {
        let temporary = store.directory(manifest).appendingPathComponent("export-tmp", isDirectory: true)
        try? FileManager.default.removeItem(at: temporary)
        try FileManager.default.createDirectory(at: temporary, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: temporary) }
        var tracks: [RecordingTrackID: URL] = [:]
        for track in RecordingTrackID.allCases {
            let chunks = manifest.chunks.filter { $0.track == track }
                .sorted { Double($0.startFrame) / $0.sampleRate < Double($1.startFrame) / $1.sampleRate }
            guard !chunks.isEmpty else { continue }
            let url = temporary.appendingPathComponent(track.rawValue + ".caf")
            try render(chunks, from: store.chunksDirectory(manifest), to: url)
            tracks[track] = url
        }
        let output = store.file(manifest, fileName)
        try? FileManager.default.removeItem(at: output)
        let frames = try interleave(microphone: tracks[.microphone], system: tracks[.system], to: output)
        let size = try FileManager.default.attributesOfItem(atPath: output.path)[.size] as? Int64 ?? 0
        return ExportedAudio(file: fileName, sizeBytes: size, sha256: try sha256(output),
                             durationMs: Int((Double(frames) / sampleRate * 1000).rounded()))
    }

    /// Decodes a track's chunks into one 48 kHz mono Float32 CAF starting at position 0.
    private static func render(_ chunks: [RecordingChunk], from directory: URL, to url: URL) throws {
        let mono = monoFormat(sampleRate: sampleRate)
        let output = try AVAudioFile(forWriting: url, settings: mono.settings, commonFormat: .pcmFormatFloat32, interleaved: false)
        var written: Int64 = 0
        for chunk in chunks {
            let start = Int64((Double(chunk.startFrame) / chunk.sampleRate * sampleRate).rounded())
            if start > written {
                try writeSilence(start - written, to: output, format: mono)
                written = start
            }
            var skip = written - start
            let input = try AVAudioFile(forReading: directory.appendingPathComponent(chunk.file))
            guard let converter = AVAudioConverter(from: input.processingFormat, to: mono) else {
                throw CaptureError.deviceFailed(chunk.track, "unsupported chunk format")
            }
            var finished = false
            while true {
                guard let out = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: block) else { break }
                var readError: Error?
                let status = converter.convert(to: out, error: nil) { _, inputStatus in
                    // Reading at the end throws eofErr instead of returning zero frames.
                    if finished || input.framePosition >= input.length { finished = true; inputStatus.pointee = .endOfStream; return nil }
                    guard let buffer = AVAudioPCMBuffer(pcmFormat: input.processingFormat, frameCapacity: block) else {
                        inputStatus.pointee = .endOfStream; return nil
                    }
                    do { try input.read(into: buffer, frameCount: block) } catch { readError = error }
                    if buffer.frameLength == 0 { finished = true; inputStatus.pointee = .endOfStream; return nil }
                    inputStatus.pointee = .haveData
                    return buffer
                }
                if let readError { throw readError }
                if status == .error { throw CaptureError.deviceFailed(chunk.track, "conversion failed") }
                let produced = Int64(out.frameLength)
                if produced > 0 {
                    let dropped = min(skip, produced)
                    skip -= dropped
                    if dropped < produced {
                        try write(out, from: Int(dropped), to: output)
                        written += produced - dropped
                    }
                }
                if status == .endOfStream || (status == .inputRanDry && produced == 0) { break }
            }
        }
        output.close()
    }

    private static func interleave(microphone: URL?, system: URL?, to url: URL) throws -> Int64 {
        let stereo = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: 2, interleaved: false)!
        let output = try AVAudioFile(forWriting: url, settings: [
            AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 2, AVEncoderBitRateKey: 128_000,
        ], commonFormat: .pcmFormatFloat32, interleaved: false)
        let inputs = try [microphone, system].map { try $0.map(AVAudioFile.init(forReading:)) }
        let mono = monoFormat(sampleRate: sampleRate)
        var total: Int64 = 0
        while true {
            guard let out = AVAudioPCMBuffer(pcmFormat: stereo, frameCapacity: block),
                  let channels = out.floatChannelData else { break }
            var produced: AVAudioFrameCount = 0
            for (channel, input) in inputs.enumerated() {
                channels[channel].initialize(repeating: 0, count: Int(block))
                guard let input, input.framePosition < input.length,
                      let buffer = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: block) else { continue }
                try input.read(into: buffer, frameCount: block)
                if let data = buffer.floatChannelData?[0] { channels[channel].update(from: data, count: Int(buffer.frameLength)) }
                produced = max(produced, buffer.frameLength)
            }
            guard produced > 0 else { break }
            out.frameLength = produced
            try output.write(from: out)
            total += Int64(produced)
        }
        output.close()
        return total
    }

    private static func write(_ buffer: AVAudioPCMBuffer, from start: Int, to file: AVAudioFile) throws {
        if start == 0 { return try file.write(from: buffer) }
        let count = Int(buffer.frameLength) - start
        guard let slice = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: AVAudioFrameCount(count)),
              let source = buffer.floatChannelData?[0], let target = slice.floatChannelData?[0] else { return }
        slice.frameLength = AVAudioFrameCount(count)
        target.update(from: source + start, count: count)
        try file.write(from: slice)
    }

    private static func writeSilence(_ count: Int64, to file: AVAudioFile, format: AVAudioFormat) throws {
        var remaining = count
        while remaining > 0 {
            let size = AVAudioFrameCount(min(remaining, Int64(block)))
            guard let silence = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: size) else { return }
            silence.frameLength = size
            silence.floatChannelData?[0].initialize(repeating: 0, count: Int(size))
            try file.write(from: silence)
            remaining -= Int64(size)
        }
    }

    public static func sha256(_ url: URL) throws -> String {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        while let data = try handle.read(upToCount: 1 << 20), !data.isEmpty { hasher.update(data: data) }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }
}
